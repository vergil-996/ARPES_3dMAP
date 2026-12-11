# -*- coding: utf-8 -*-
"""分析工作区：左侧常驻页面树 + 右侧画布，页面记录由本模块统一持有。

页面身份一律是 ``page_id``（随机 UUID，主页固定为 ``home``）；来源关系走
``AnalysisPageSpec.source_page_id``，树的父子结构由它推导，排序由 ``_tab_order``
（会话内也跨重启保存，见 ``_save_tab_order``）决定。自定义分组是支持嵌套的
应用级区域，分组页面是带新 ``page_id`` 的副本；切换数据源只换下来源树，分组保持不变。

改名、删除、排序和分组复制都先在本模块落地，再通过信号通知宿主：
``page_closed`` 逐页发出（先子后父），单页与多页删除均直接执行。
"""
import copy
import json
import uuid
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Sequence

from PyQt5.QtCore import QSettings, Qt, QTimer, pyqtSignal
from PyQt5.QtWidgets import (
    QDialog,
    QDialogButtonBox,
    QFrame,
    QHBoxLayout,
    QInputDialog,
    QLabel,
    QLineEdit,
    QSplitter,
    QVBoxLayout,
    QWidget,
)

import bandscope.ui.theme as theme
from bandscope.ui.page_tree import PageGroupEntry, PageTreeEntry, PageTreePanel
from bandscope.ui.view_grid import MAX_VIEWS, ViewGrid, ViewGridEntry

#: 页面树初始宽度、最小宽度，以及画布至少保留的宽度。
NAV_INITIAL_WIDTH = 226
NAV_MIN_WIDTH = 180
CANVAS_MIN_WIDTH = 320

def unique_title_among(existing_titles, base_title) -> str:
    """同名时追加 ``_2``、``_3``…；调用方负责把当前页自己排除在外。"""
    base_title = str(base_title)
    existing = {str(title) for title in existing_titles}
    if base_title not in existing:
        return base_title
    suffix = 2
    while f"{base_title}_{suffix}" in existing:
        suffix += 1
    return f"{base_title}_{suffix}"


class PageRenameDialog(QDialog):
    """页面改名输入框；空名称不允许提交。"""

    def __init__(self, parent, title):
        super().__init__(parent)
        self.setWindowTitle("重命名页面")
        self.setModal(True)
        self.setMinimumWidth(380)
        self.setStyleSheet(f"QDialog {{ background-color: {theme.BG_2}; }}")
        root = QVBoxLayout(self)
        root.setContentsMargins(18, 16, 18, 16)
        root.setSpacing(10)

        label = QLabel("页面名称：", self)
        label.setStyleSheet(theme.field_label_qss())
        root.addWidget(label)

        self.edit = QLineEdit(self)
        self.edit.setFixedHeight(32)
        self.edit.setStyleSheet(theme.value_input_qss())
        self.edit.setText(str(title or ""))
        self.edit.setPlaceholderText("输入新的页面名称")
        self.edit.selectAll()
        root.addWidget(self.edit)

        self.error_label = QLabel(self)
        self.error_label.setStyleSheet(f"color: {theme.DANGER}; background: transparent;")
        self.error_label.hide()
        root.addWidget(self.error_label)

        row = QHBoxLayout()
        row.addStretch()
        self.buttons = QDialogButtonBox(
            QDialogButtonBox.Ok | QDialogButtonBox.Cancel, Qt.Horizontal, self
        )
        self.buttons.button(QDialogButtonBox.Ok).setText("确定")
        self.buttons.button(QDialogButtonBox.Cancel).setText("取消")
        for button in self.buttons.buttons():
            button.setFixedHeight(32)
            accept_role = self.buttons.buttonRole(button) == QDialogButtonBox.AcceptRole
            theme.style_push_button(button, "primary" if accept_role else "secondary")
        self.buttons.accepted.connect(self._on_accept)
        self.buttons.rejected.connect(self.reject)
        self.edit.returnPressed.connect(self._on_accept)
        row.addWidget(self.buttons)
        root.addLayout(row)

    def _on_accept(self):
        if not self.edit.text().strip():
            self.error_label.setText("名称不能为空。")
            self.error_label.show()
            return
        self.accept()

    def page_title(self) -> str:
        return self.edit.text().strip()


@dataclass(frozen=True)
class PageGroup:
    group_id: str
    title: str
    parent_group_id: Optional[str] = None


@dataclass
class AnalysisPageSpec:
    page_id: str
    title: str
    page_kind: str
    source_module: str
    params: Dict[str, Any] = field(default_factory=dict)
    activation_seq: int = 0
    closeable: bool = True
    source_page_id: Optional[str] = None
    source_title: Optional[str] = None
    data_scope_id: str = "full"
    #: 自动命名算出的底层默认名；``None`` 表示与 ``title`` 相同。
    auto_title: Optional[str] = None
    #: 用户是否改过名。改过名后自动命名只更新 ``auto_title``，不动显示名。
    title_overridden: bool = False
    #: 仅分组副本有值；普通页面仍按来源关系显示在原树中。
    group_id: Optional[str] = None

    def __post_init__(self):
        if self.page_kind == "time_integral":
            self.page_kind = "home"


@dataclass
class ViewRecord:
    """一个视图对象：绑定一个页面，带最近一次渲染的快照。

    同一页面最多开一个视图，所以页面显示状态（相机、色阶、区间）仍按页面唯一，
    视图只负责「摆在哪一格、显示哪一页」。
    """

    view_id: str
    page_id: str
    #: 非活动视图显示的静态快照（``QPixmap`` 或 ``None``）。
    snapshot: Any = None


class ResultWorkspace(QWidget):
    page_added = pyqtSignal(str)
    page_activated = pyqtSignal(str)
    #: 全局分组副本激活前，由宿主确认并切换到其所属数据源。
    group_page_activation_requested = pyqtSignal(str)
    page_closed = pyqtSignal(str)
    #: 删除左侧根页面 = 关闭整份数据源；由宿主接管，不做逐页删除。
    source_close_requested = pyqtSignal(str)
    #: 页面标题等展示信息更新后发出（改名、改名撤销、自动命名刷新）。
    page_updated = pyqtSignal(str)
    #: 用户要求改名 / 恢复自动名称；应用层负责弹窗、去重与落地。
    page_rename_requested = pyqtSignal(str)
    page_restore_name_requested = pyqtSignal(str)
    #: 视图对象：新增、关闭、激活、顺序变化，以及拖入被拒（页面 id、原因）。
    view_opened = pyqtSignal(str)
    view_closed = pyqtSignal(str)
    view_activated = pyqtSignal(str)
    #: 视图即将失焦（切换渲染面之前发出）：宿主先落盘旧页状态并收起工具条。
    view_deactivating = pyqtSignal(str)
    view_order_changed = pyqtSignal()
    view_open_rejected = pyqtSignal(str, str)
    #: 来源树整体换入 / 换出（加载、切换、关闭数据源）：所有视图需要重渲染一遍。
    source_tree_changed = pyqtSignal()

    def __init__(
        self,
        display_widget: QWidget,
        parent=None,
        *,
        surface_factory=None,
        surface_destroyer=None,
        surface_activator=None,
    ):
        super().__init__(parent)
        self.display_widget = display_widget if display_widget is not None else QWidget()
        self.home_page_id: Optional[str] = None
        self.current_page_id: Optional[str] = None
        self.activation_counter = 0
        self.page_specs: Dict[str, AnalysisPageSpec] = {}
        self.title_to_page_id: Dict[str, str] = {}
        self.activation_history = []
        self.children_by_parent: Dict[Optional[str], list] = {}
        self._groups: List[PageGroup] = []
        # 视图记录归工作区：页面记录不动，视图只引用 page_id。
        self.views: Dict[str, ViewRecord] = {}
        self.view_order: List[str] = []
        self.active_view_id: Optional[str] = None
        self._view_rebind_enabled = True
        #: activate_view() 先切渲染面再激活页面：页面激活那一刻已经发生过视图切换。
        self._pending_view_switch = False
        #: 最近一次 activate_page() 是否伴随视图切换（已发出 view_deactivating）。
        #: 宿主据此区分「同视图重绑到另一页」与「切到另一个视图」。
        self.activation_view_switched = False
        # 第二期：每个视图自己的渲染面由宿主提供；没有工厂时退回单一画布。
        self._surface_factory = surface_factory
        self._surface_destroyer = surface_destroyer
        self._surface_activator = surface_activator

        self.settings = QSettings("ARPES", "ARPES_3dMAP")
        raw_order = self.settings.value("result_workspace/tab_order", "", type=str)
        try:
            self._tab_order = json.loads(raw_order) if raw_order else []
        except (TypeError, ValueError, json.JSONDecodeError):
            self._tab_order = []

        self.setObjectName("result_workspace")

        root = QHBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(0)

        self.content_frame = QFrame(self)
        self.content_frame.setObjectName("result_content_frame")
        self.content_layout = QVBoxLayout(self.content_frame)
        self.content_layout.setContentsMargins(18, 6, 18, 10)
        self.content_layout.setSpacing(12)

        # 视图网格取代「直接摆一个画布」：唯一的实时渲染面交给网格托管，
        # 网格只在视图之间移动它的几何，不重新设置父控件。
        self.view_grid = ViewGrid(self.content_frame)
        if surface_factory is None:
            self.view_grid.attach_stage(self.display_widget)
        self.view_grid.view_close_requested.connect(self.close_view)
        self.view_grid.view_swap_requested.connect(self.swap_views)
        self.content_layout.addWidget(self.view_grid, stretch=1)

        self.page_tree = PageTreePanel(self)
        self.page_tree.page_activated.connect(self._on_tree_page_activated)
        self.page_tree.rename_committed.connect(self.apply_page_rename)
        self.page_tree.restore_name_requested.connect(self.page_restore_name_requested)
        self.page_tree.delete_requested.connect(self.delete_page)
        self.page_tree.pages_delete_requested.connect(self.delete_pages)
        self.page_tree.reorder_requested.connect(self.move_page_within_siblings)
        self.page_tree.group_create_requested.connect(self.request_create_group)
        self.page_tree.subgroup_create_requested.connect(self.request_create_group)
        self.page_tree.group_rename_requested.connect(self.request_rename_group)
        self.page_tree.group_delete_requested.connect(self.delete_group)
        self.page_tree.group_copy_page_requested.connect(self.copy_page_to_group)

        self.splitter = QSplitter(Qt.Horizontal, self)
        self.splitter.setObjectName("result_splitter")
        self.splitter.setChildrenCollapsible(False)
        self.splitter.setHandleWidth(1)
        self.page_tree.setMinimumWidth(NAV_MIN_WIDTH)
        self.splitter.addWidget(self.page_tree)
        self.content_frame.setMinimumWidth(CANVAS_MIN_WIDTH)
        self.splitter.addWidget(self.content_frame)
        self.splitter.setStretchFactor(0, 0)
        self.splitter.setStretchFactor(1, 1)
        self.splitter.setSizes([self._load_nav_width(), 1000])
        root.addWidget(self.splitter)

        # 拖动分隔条时不要每个像素都写一次设置。
        self._nav_width_timer = QTimer(self)
        self._nav_width_timer.setSingleShot(True)
        self._nav_width_timer.setInterval(400)
        self._nav_width_timer.timeout.connect(self.save_nav_width)
        self.splitter.splitterMoved.connect(lambda *_: self._nav_width_timer.start())

        self.setStyleSheet(
            """
            QWidget#result_workspace {
                background-color: %(BG0)s;
            }
            QFrame#result_content_frame {
                background-color: %(BG0)s;
                border: none;
            }
            QToolButton {
                background-color: transparent;
                color: %(T2)s;
                border: none;
                border-radius: 6px;
                font-weight: 500;
            }
            QToolButton:hover {
                background-color: %(DANGER_SOFT)s;
                color: %(DANGER)s;
            }
            QSplitter#result_splitter::handle {
                background-color: %(BORD)s;
            }
            QSplitter#result_splitter::handle:hover {
                background-color: %(ACC_DIM)s;
            }
            """ % theme.QSS_TOKENS
        )

    # ------------------------------------------------------------------
    # 栏宽
    # ------------------------------------------------------------------
    def _load_nav_width(self) -> int:
        stored = self.settings.value("result_workspace/nav_width", 0)
        try:
            width = int(stored)
        except (TypeError, ValueError):
            width = 0
        return width if width >= NAV_MIN_WIDTH else NAV_INITIAL_WIDTH

    def save_nav_width(self):
        try:
            self.settings.setValue("result_workspace/nav_width", int(self.nav_width()))
        except Exception:
            pass

    def nav_width(self) -> int:
        sizes = self.splitter.sizes()
        return int(sizes[0]) if sizes else NAV_INITIAL_WIDTH

    def set_nav_width(self, width: int):
        """设置页面树宽度（受最小宽度与画布最小宽度约束）。"""
        total = sum(self.splitter.sizes())
        target = max(NAV_MIN_WIDTH, int(width))
        target = min(target, max(NAV_MIN_WIDTH, total - CANVAS_MIN_WIDTH))
        self.splitter.setSizes([target, max(1, total - target)])

    # ------------------------------------------------------------------
    # 页面登记
    # ------------------------------------------------------------------
    def set_footer_widget(self, widget: QWidget):
        """在画布正下方挂一个常驻底部条（如时间轴横条），随所有显示页共现。"""
        self.footer_widget = widget
        self.content_layout.addWidget(widget)

    def insert_footer_widget(self, widget: QWidget, before: QWidget):
        self.content_layout.insertWidget(self.content_layout.indexOf(before), widget)

    def set_home_page(self, spec: AnalysisPageSpec):
        # 主页是否可删除由调用方决定：多数据源下删除根页面等于关闭整份数据源。
        self.home_page_id = spec.page_id
        self._add_page(spec)
        self.activate_page(spec.page_id)

    def add_pinned_page(self, spec: AnalysisPageSpec, activate: bool = False) -> AnalysisPageSpec:
        spec.closeable = False
        if spec.page_id in self.page_specs:
            self.page_specs[spec.page_id].closeable = False
            if activate:
                self.activate_page(spec.page_id)
            return self.page_specs[spec.page_id]

        self._add_page(spec)
        if activate:
            self.activate_page(spec.page_id)
        return spec

    def ensure_page(self, spec: AnalysisPageSpec) -> AnalysisPageSpec:
        existing_id = self.title_to_page_id.get(spec.title)
        if existing_id is not None:
            self.activate_page(existing_id)
            return self.page_specs[existing_id]

        self._add_page(spec)
        self.activate_page(spec.page_id)
        return spec

    def add_page(self, spec: AnalysisPageSpec) -> AnalysisPageSpec:
        self._add_page(spec)
        self.activate_page(spec.page_id)
        return spec

    def add_result_page(self, spec: AnalysisPageSpec) -> Optional[str]:
        """新建结果页：登记页面但不覆盖活动视图；优先开新视图并移焦。

        满 6 个视图时只登记页面并发 ``view_open_rejected``：结果不丢，活动视图与
        当前页都不变，用户关掉一个视图后可以从页面树把它拖进来。
        """
        self._add_page(spec)
        existing = self.view_for_page(spec.page_id)
        if existing is not None:
            self.activate_view(existing)
            return existing
        if len(self.view_order) >= MAX_VIEWS:
            self.view_open_rejected.emit(str(spec.page_id), "max_views")
            return None
        view_id = self._create_view(spec.page_id)
        self.activate_view(view_id)
        return view_id

    def _emit_view_deactivating(self, view_id):
        """切换渲染面之前通知宿主：旧视图要失焦了。"""
        if view_id is None or view_id not in self.views:
            return
        self.view_deactivating.emit(str(view_id))

    def add_page_inactive(self, spec: AnalysisPageSpec) -> AnalysisPageSpec:
        """登记新页但不切换当前页。

        后台任务完成后由宿主建结果页时用它：用户正在看什么就继续看什么，结果页
        挂在来源页下面等着被点开。
        """
        self._add_page(spec, reveal=False)
        return spec

    def _add_page(self, spec: AnalysisPageSpec, *, reveal=True):
        if spec.auto_title is None:
            # 建页时的标题就是该页的自动名字；此后自动命名只更新它。
            spec.auto_title = str(spec.title)
        self.page_specs[spec.page_id] = spec
        self._ensure_source_title(spec)
        self._add_to_tab_order(spec.page_id)
        self._rebuild_title_index()
        self._refresh_navigation_layout()
        self.page_added.emit(spec.page_id)
        if reveal and spec.page_id != self.home_page_id:
            # 新页面自动展开祖先并定位；被搜索隐藏时先清空搜索。
            self.page_tree.reveal_page(spec.page_id)

    # ------------------------------------------------------------------
    # 自定义分组与页面副本
    # ------------------------------------------------------------------
    @property
    def groups(self):
        return tuple(self._groups)

    def group_by_id(self, group_id) -> Optional[PageGroup]:
        return next((group for group in self._groups if group.group_id == group_id), None)

    def create_group(self, title="新建分组", parent_group_id=None) -> PageGroup:
        if parent_group_id is not None and self.group_by_id(parent_group_id) is None:
            raise ValueError("父分组不存在")
        name = str(title or "").strip() or "新建分组"
        name = unique_title_among((group.title for group in self._groups), name)
        group = PageGroup(uuid.uuid4().hex, name, parent_group_id)
        self._groups.append(group)
        self._refresh_navigation_layout()
        return group

    def request_create_group(self, parent_group_id=None):
        dialog_title = "新建子分组" if parent_group_id is not None else "新建分组"
        title, accepted = QInputDialog.getText(
            self, dialog_title, "分组名称：", text="新建分组"
        )
        if accepted:
            return self.create_group(title, parent_group_id)
        return None

    def rename_group(self, group_id, title) -> Optional[str]:
        group = self.group_by_id(group_id)
        if group is None:
            return None
        name = str(title or "").strip()
        if not name:
            return group.title
        name = unique_title_among(
            (item.title for item in self._groups if item.group_id != group_id), name
        )
        index = self._groups.index(group)
        self._groups[index] = PageGroup(group.group_id, name, group.parent_group_id)
        self._refresh_navigation_layout()
        return name

    def request_rename_group(self, group_id):
        group = self.group_by_id(group_id)
        if group is None:
            return None
        title, accepted = QInputDialog.getText(
            self, "重命名分组", "分组名称：", text=group.title
        )
        if accepted:
            return self.rename_group(group_id, title)
        return None

    def delete_group(self, group_id) -> bool:
        if self.group_by_id(group_id) is None:
            return False
        branch_ids = set()
        pending = [group_id]
        while pending:
            current_id = pending.pop()
            if current_id in branch_ids:
                continue
            branch_ids.add(current_id)
            pending.extend(
                group.group_id
                for group in self._groups
                if group.parent_group_id == current_id
            )
        page_ids = [
            page_id
            for page_id, spec in self.page_specs.items()
            if spec.group_id in branch_ids
        ]
        if page_ids:
            self.delete_pages(page_ids)
        self._groups = [
            group for group in self._groups if group.group_id not in branch_ids
        ]
        self._refresh_navigation_layout()
        return True

    def copy_page_to_group(self, page_id, group_id) -> Optional[AnalysisPageSpec]:
        source = self.page_specs.get(page_id)
        if source is None or self.group_by_id(group_id) is None:
            return None
        copied = copy.deepcopy(source)
        copied.page_id = uuid.uuid4().hex
        while copied.page_id in self.page_specs:
            copied.page_id = uuid.uuid4().hex
        copied.title = self.unique_page_title(f"{source.title} 副本")
        copied.activation_seq = 0
        copied.closeable = True
        copied.group_id = str(group_id)
        self.add_page(copied)
        return copied

    def _group_page_specs(self) -> Dict[str, AnalysisPageSpec]:
        return {
            page_id: spec
            for page_id, spec in self.page_specs.items()
            if spec.group_id is not None
        }

    def _group_tab_order(self) -> List[str]:
        group_pages = self._group_page_specs()
        return [page_id for page_id in self._tab_order if page_id in group_pages]

    def replace_pages(self, pages, home_page_id, target_page_id):
        """Install a validated tree without activation callbacks or global preferences."""
        previous_view_id = self.active_view_id
        activated_view_id = None
        blocked = self.blockSignals(True)
        try:
            group_pages = self._group_page_specs()
            group_order = self._group_tab_order()
            for page in pages:
                page.group_id = None
            self.page_specs = {**group_pages, **{p.page_id: p for p in pages}}
            self._drop_views_for_missing_pages()
            self.source_tree_changed.emit()
            self.home_page_id = home_page_id
            self._tab_order = [
                p.page_id for p in pages if p.page_id != home_page_id
            ] + group_order
            self.activation_history = []
            self._rebuild_title_index()
            self.page_tree.clear_search()
            self.activate_page(target_page_id)
            self.page_tree.reveal_page(target_page_id)
            if self.active_view_id is not None and self.active_view_id != previous_view_id:
                activated_view_id = self.active_view_id
        finally:
            self.blockSignals(blocked)
        # 整棵树换入期间信号是阻断的：活动视图若在这里新建或换主，宿主收不到
        # 「视图已激活」，画布悬浮工具条会停在失焦收起的状态（打开数据源、关闭全部
        # 数据源、恢复复现文件都走这里）。信号恢复后补发一次，与正常激活路径等价。
        if activated_view_id is not None:
            self.view_activated.emit(activated_view_id)

    # ------------------------------------------------------------------
    # 多数据源：来源树换入换出，全局分组保持不动
    # ------------------------------------------------------------------
    def export_source_state(self) -> dict:
        """只捕获当前数据源的来源树；全局分组不进入会话状态包。"""
        local_pages = {
            page_id: spec
            for page_id, spec in self.page_specs.items()
            if spec.group_id is None
        }
        current_id = self.current_page_id
        if current_id not in local_pages:
            current_id = self.home_page_id
        return {
            "pages": list(local_pages.values()),
            "order": [page_id for page_id in self._tab_order if page_id in local_pages],
            "home": self.home_page_id,
            "current": current_id,
            "activation_seq": int(self.activation_counter),
            "history": [
                page_id for page_id in self.activation_history if page_id in local_pages
            ],
            "navigation": self.page_tree.export_navigation_state(),
        }

    def install_source_state(self, state) -> Optional[AnalysisPageSpec]:
        """安装另一份数据源的来源树，保留当前全局分组及其页面。"""
        state = state or {}
        group_pages = self._group_page_specs()
        group_order = self._group_tab_order()
        pages = [
            page for page in state.get("pages") or () if page.group_id is None
        ]
        local_pages = {page.page_id: page for page in pages}
        self.page_specs = {**group_pages, **local_pages}
        self._drop_views_for_missing_pages()
        self.home_page_id = state.get("home") if state.get("home") in local_pages else None
        self._tab_order = [
            page_id
            for page_id in state.get("order") or ()
            if page_id in local_pages and page_id != self.home_page_id
        ] + group_order
        self.activation_history = [
            page_id
            for page_id in state.get("history") or ()
            if page_id in local_pages
        ]
        self.activation_counter = max(
            int(self.activation_counter),
            int(state.get("activation_seq") or 0),
            max((int(page.activation_seq) for page in pages), default=0),
        )
        target_id = state.get("current")
        if target_id not in self.page_specs:
            target_id = self.home_page_id
        self.current_page_id = target_id if target_id in self.page_specs else None
        self._rebuild_title_index()
        self._refresh_navigation_layout()
        self.page_tree.restore_navigation_state(state.get("navigation") or {})
        if self.current_page_id is not None:
            self.page_tree.set_current_page(self.current_page_id)
        activated_view_id = self._sync_view_binding(self.current_page_id)
        if activated_view_id is not None:
            self.view_activated.emit(activated_view_id)
        # 整棵树换入完成、当前页与视图绑定都落定之后才通知重渲染：提前发会让
        # 批量重渲染按旧绑定排队，之后把焦点抢回已经不存在的视图。
        self.source_tree_changed.emit()
        return self.current_spec()

    def detach_source_state(self) -> dict:
        """摘下来源树并保留全局分组；不发 ``page_closed``。"""
        state = self.export_source_state()
        group_pages = self._group_page_specs()
        self.page_specs = group_pages
        self._drop_views_for_missing_pages()
        self.source_tree_changed.emit()
        self.home_page_id = None
        self.current_page_id = None
        self._tab_order = self._group_tab_order()
        self.activation_history = []
        self.activation_counter = 0
        self._rebuild_title_index()
        self._rebuild_children_map()
        self.page_tree.clear_search()
        self._refresh_navigation_layout()
        self.page_tree.set_current_page(None)
        self._sync_view_binding(None)
        return state

    def detach_all_pages(self) -> List[str]:
        """关闭当前源时只摘下来源树页面，全局副本由宿主按页面归属清理。"""
        group_pages = self._group_page_specs()
        removed = self._order_for_removal(
            [page_id for page_id in self.page_specs if page_id not in group_pages]
        )
        self.page_specs = group_pages
        self._drop_views_for_missing_pages()
        self.source_tree_changed.emit()
        self.home_page_id = None
        self.current_page_id = None
        self._tab_order = self._group_tab_order()
        self.activation_history = []
        self.activation_counter = 0
        self._rebuild_title_index()
        self._rebuild_children_map()
        for page_id in removed:
            self.page_closed.emit(page_id)
        self._refresh_navigation_layout()
        self.page_tree.set_current_page(None)
        self._sync_view_binding(None)
        return removed

    def _rebuild_title_index(self):
        self.title_to_page_id = {}
        for page_id, spec in self.page_specs.items():
            self.title_to_page_id[spec.title] = page_id

    def _parent_page_id(self, spec):
        source_id = spec.source_page_id
        if source_id and source_id != spec.page_id and source_id in self.page_specs:
            return source_id
        return None

    def _parent_page_id_for_id(self, page_id):
        spec = self.page_specs.get(page_id)
        if spec is None:
            return None
        return self._parent_page_id(spec)

    def _ensure_source_title(self, spec):
        if spec.source_title:
            return
        source_id = spec.source_page_id
        if source_id and source_id in self.page_specs:
            spec.source_title = self.page_specs[source_id].title

    def _is_top_level_page(self, page_id):
        parent_id = self._parent_page_id_for_id(page_id)
        if parent_id is None:
            return True
        return parent_id == self.home_page_id

    # ------------------------------------------------------------------
    # 顺序
    # ------------------------------------------------------------------
    def _ordered_page_ids(self) -> List[str]:
        """主页在最前，其余按 ``_tab_order`` 排序；未登记的页面排在最后。"""
        ordered: List[str] = []
        seen = set()
        for page_id in [self.home_page_id] + list(self._tab_order) + list(self.page_specs):
            if page_id is None or page_id in seen or page_id not in self.page_specs:
                continue
            seen.add(page_id)
            ordered.append(page_id)
        return ordered

    def _rebuild_children_map(self):
        """按 ``_tab_order`` 的顺序列出各组同级页面（真正的显示顺序）。"""
        self.children_by_parent = {}
        for page_id in self._ordered_page_ids():
            parent_id = self._parent_page_id(self.page_specs[page_id])
            self.children_by_parent.setdefault(parent_id, []).append(page_id)

    def _ordered_top_level_ids(self) -> List[str]:
        return [pid for pid in self._ordered_page_ids() if self._is_top_level_page(pid)]

    def move_page_within_siblings(self, dragged_id, reference_id, before=True) -> bool:
        """同级排序：只挪动 ``_tab_order`` 里的相对位置，其它同级组不受影响。"""
        if dragged_id == reference_id:
            return False
        if self.page_tree.search_text().strip():
            return False
        if dragged_id not in self.page_specs or reference_id not in self.page_specs:
            return False
        if dragged_id == self.home_page_id or reference_id == self.home_page_id:
            return False
        if self._parent_page_id_for_id(dragged_id) != self._parent_page_id_for_id(reference_id):
            return False

        order = [pid for pid in self._tab_order if pid in self.page_specs]
        if dragged_id not in order or reference_id not in order:
            return False
        order.remove(dragged_id)
        index = order.index(reference_id)
        order.insert(index if before else index + 1, dragged_id)
        for page_id in self.page_specs:
            if page_id != self.home_page_id and page_id not in order:
                order.append(page_id)
        self._tab_order = order
        self._save_tab_order()
        self._refresh_navigation_layout()
        return True

    def _save_tab_order(self):
        try:
            self.settings.setValue(
                "result_workspace/tab_order",
                json.dumps(self._tab_order, ensure_ascii=False),
            )
        except Exception:
            pass

    def _add_to_tab_order(self, page_id):
        if page_id == self.home_page_id:
            return
        if page_id not in self._tab_order:
            self._tab_order.append(page_id)
            self._save_tab_order()

    def _drop_from_tab_order(self, page_ids) -> bool:
        removed = set(page_ids)
        remaining = [pid for pid in self._tab_order if pid not in removed]
        if len(remaining) == len(self._tab_order):
            return False
        self._tab_order = remaining
        self._save_tab_order()
        return True

    # ------------------------------------------------------------------
    # 导航刷新
    # ------------------------------------------------------------------
    def _page_tree_entries(self) -> Dict[str, PageTreeEntry]:
        return {
            page_id: PageTreeEntry(
                page_id=page_id,
                title=str(spec.title),
                page_kind=str(spec.page_kind),
                scope_label=str(spec.params.get("data_scope_label") or ""),
                renameable=spec.page_kind != "control_panel",
                deletable=bool(spec.closeable),
                group_id=spec.group_id,
            )
            for page_id, spec in self.page_specs.items()
        }

    def _refresh_navigation_layout(self):
        self._rebuild_children_map()
        self.page_tree.set_pages(
            self._page_tree_entries(),
            self.children_by_parent,
            self.current_page_id,
            [
                PageGroupEntry(group.group_id, group.title, group.parent_group_id)
                for group in self._groups
            ],
        )

    def refresh_navigation(self):
        self._refresh_navigation_layout()
        self.page_tree.set_current_page(self.current_page_id)

    def refresh_page_row(self, page_id):
        """只刷新单页在树里的标题/提示，避免整树重建。"""
        spec = self.page_specs.get(page_id)
        if spec is None:
            self._refresh_navigation_layout()
            return
        self.page_tree.update_entry(self._page_tree_entries()[page_id])

    def visible_page_ids(self) -> List[str]:
        """树中当前可见行的顺序；数字切页以此为准。"""
        return self.page_tree.visible_page_ids()

    # ------------------------------------------------------------------
    # 激活与页眉
    # ------------------------------------------------------------------
    def _on_tree_page_activated(self, page_id):
        spec = self.page_specs.get(page_id)
        if spec is None:
            return
        if spec.group_id is not None:
            self.group_page_activation_requested.emit(page_id)
            return
        self.activate_page(page_id)

    def _scroll_active_page_into_view(self):
        self.page_tree.set_current_page(self.current_page_id)

    def activate_page(self, page_id: str):
        # 先取走标记：页面不存在时也要清掉，免得下一次激活被误判成视图切换。
        view_switched = self._pending_view_switch
        self._pending_view_switch = False
        if page_id not in self.page_specs:
            return

        self.current_page_id = page_id
        self.activation_counter += 1

        spec = self.page_specs[page_id]
        spec.activation_seq = self.activation_counter

        self.activation_history = [pid for pid in self.activation_history if pid != page_id]
        self.activation_history.append(page_id)

        # 失焦钩子与渲染面切换必须在页面激活之前；view_activated 留到页面激活之后，
        # 与 activate_view() 严格同序：失焦 → 切渲染面 → 页面激活 → 聚焦。
        activated_view_id = self._sync_view_binding(page_id)
        self.activation_view_switched = bool(view_switched or activated_view_id is not None)
        self._refresh_navigation_layout()
        self._scroll_active_page_into_view()
        self.page_activated.emit(page_id)
        if activated_view_id is not None:
            self.view_activated.emit(activated_view_id)

    # ------------------------------------------------------------------
    # 视图
    # ------------------------------------------------------------------
    def view_for_page(self, page_id) -> Optional[str]:
        """返回显示该页面的视图；同一页面只允许开一个视图。"""
        for view_id in self.view_order:
            record = self.views.get(view_id)
            if record is not None and record.page_id == page_id:
                return view_id
        return None

    def _create_view(self, page_id) -> str:
        view_id = uuid.uuid4().hex
        while view_id in self.views:
            view_id = uuid.uuid4().hex
        self.views[view_id] = ViewRecord(view_id=view_id, page_id=page_id)
        self.view_order.append(view_id)
        self._attach_view_surfaces(view_id)
        self.view_opened.emit(view_id)
        return view_id

    def _attach_view_surfaces(self, view_id):
        """第二期：给新视图要一套自己的渲染面并放进它的格子。"""
        if self._surface_factory is None:
            return
        surfaces = self._surface_factory(view_id)
        self.view_grid.attach_surface(view_id, getattr(surfaces, "stack", surfaces))

    def _release_view_surfaces(self, view_id):
        if self._surface_destroyer is not None:
            self._surface_destroyer(view_id)

    def _activate_view_surfaces(self, view_id):
        if self._surface_activator is not None:
            self._surface_activator(view_id)

    def open_view_for_page(self, page_id) -> Optional[str]:
        """拖到右侧：已打开的页面只聚焦，满 6 个拒绝，否则新增视图并激活。"""
        if page_id not in self.page_specs:
            return None
        existing = self.view_for_page(page_id)
        if existing is not None:
            self.activate_view(existing)
            return existing
        if len(self.view_order) >= MAX_VIEWS:
            self.view_open_rejected.emit(str(page_id), "max_views")
            return None
        view_id = self._create_view(page_id)
        self.activate_view(view_id)
        return view_id

    def ensure_view_for_page(self, page_id) -> Optional[str]:
        """加载 / 换源后保证至少有一个视图；已满时不强行新增。"""
        if page_id is None or page_id not in self.page_specs:
            return None
        existing = self.view_for_page(page_id)
        if existing is not None:
            return existing
        if len(self.view_order) >= MAX_VIEWS:
            return None
        return self._create_view(page_id)

    def activate_view(self, view_id) -> bool:
        """把视图设为活动视图；页面不同时顺带激活它的页面。"""
        record = self.views.get(view_id)
        if record is None:
            return False
        if record.page_id != self.current_page_id:
            self._emit_view_deactivating(self.active_view_id)
            self.active_view_id = view_id
            # 先切渲染面、再激活页面：页面激活会同步触发宿主刷新，渲染面晚一步切，
            # 这一帧就画在上一个视图的画布上——新视图空白，上一个视图被换成别的页面。
            # 页面激活链路里不会再切渲染面（活动视图已经在这里定好）。
            self._activate_view_surfaces(view_id)
            self._pending_view_switch = True
            self.activate_page(record.page_id)
            self.view_activated.emit(view_id)
            return True
        changed = self.active_view_id != view_id
        if changed:
            self._emit_view_deactivating(self.active_view_id)
        self.active_view_id = view_id
        self._refresh_view_grid()
        self._activate_view_surfaces(view_id)
        if changed:
            self.view_activated.emit(view_id)
        return True

    def close_view(self, view_id) -> bool:
        """只关视图：页面记录、页面树与顺序都不动，也不发 ``page_closed``。"""
        record = self.views.pop(view_id, None)
        if record is None:
            return False
        index = self.view_order.index(view_id)
        self.view_order.remove(view_id)
        if view_id == self.active_view_id:
            # 渲染面还在：先让宿主按旧视图落盘并收起工具条，再回收。
            self.view_deactivating.emit(str(view_id))
        self._release_view_surfaces(view_id)
        self.view_closed.emit(view_id)
        if view_id == self.active_view_id:
            if self.view_order:
                target = self.view_order[index - 1] if index > 0 else self.view_order[0]
                self.activate_view(target)
            else:
                # 最后一个视图也关掉：右侧显示空态，但当前页保持不变。
                self.active_view_id = None
                self._refresh_view_grid()
        else:
            self._refresh_view_grid()
        return True

    def close_views_for_page(self, page_id) -> bool:
        """页面被删除 / 换源时关掉引用它的视图；不改动页面记录。"""
        view_ids = [
            view_id
            for view_id in self.view_order
            if self.views[view_id].page_id == page_id
        ]
        if not view_ids:
            return False
        if self.active_view_id in view_ids:
            self.view_deactivating.emit(str(self.active_view_id))
        for view_id in view_ids:
            self.views.pop(view_id, None)
            self.view_order.remove(view_id)
            self._release_view_surfaces(view_id)
            self.view_closed.emit(view_id)
        if self.active_view_id not in self.views:
            self.active_view_id = None
        self._refresh_view_grid()
        return True

    def _drop_views_for_missing_pages(self) -> bool:
        """页面消失（删除 / 换源 / 关源）时关掉引用它的视图。"""
        stale = [
            view_id
            for view_id in list(self.view_order)
            if self.views[view_id].page_id not in self.page_specs
        ]
        if not stale:
            return False
        if self.active_view_id in stale:
            self.view_deactivating.emit(str(self.active_view_id))
        for view_id in stale:
            self.views.pop(view_id, None)
            self.view_order.remove(view_id)
            self._release_view_surfaces(view_id)
            self.view_closed.emit(view_id)
        if self.active_view_id not in self.views:
            self.active_view_id = None
        return True

    def swap_views(self, first_id, second_id) -> bool:
        """拖动视图标题条：交换两个视图的位置。"""
        if first_id == second_id:
            return False
        if first_id not in self.views or second_id not in self.views:
            return False
        first = self.view_order.index(first_id)
        second = self.view_order.index(second_id)
        self.view_order[first], self.view_order[second] = second_id, first_id
        self._refresh_view_grid()
        self.view_order_changed.emit()
        return True

    def set_view_rebind_enabled(self, enabled: bool):
        """分组页投放时临时关闭「重绑活动视图」，以便随后显式新建视图。"""
        self._view_rebind_enabled = bool(enabled)

    def set_view_snapshot(self, view_id, pixmap):
        record = self.views.get(view_id)
        if record is None:
            return
        record.snapshot = pixmap
        self.view_grid.set_snapshot(view_id, pixmap)

    def apply_theme(self):
        """主题切换：网格样式与图标按新主题重画；预览图原样保留。

        非活动视图的预览是静态图，撤掉就等于把用户摆好的对照画面清空。
        """
        self.view_grid.apply_theme()

    def _sync_view_binding(self, page_id):
        """页面激活时同步视图绑定：已有视图→激活；否则重绑活动视图或新建。

        失焦钩子与渲染面切换在这里发出（页面激活之前）；需要补发的 view_activated
        以返回值交给调用方，在 page_activated 之后发出。没有视图切换时返回 None。
        """
        if page_id is None or page_id not in self.page_specs:
            self._refresh_view_grid()
            return None
        existing = self.view_for_page(page_id)
        previous = self.active_view_id
        if existing is not None:
            self.active_view_id = existing
        elif self._view_rebind_enabled:
            if self.active_view_id in self.views:
                self._rebind_view(self.active_view_id, page_id)
            elif len(self.view_order) < MAX_VIEWS:
                self.active_view_id = self._create_view(page_id)
            elif self.view_order:
                self.active_view_id = self.view_order[0]
                self._rebind_view(self.active_view_id, page_id)
        self._refresh_view_grid()
        if self.active_view_id != previous and self.active_view_id is not None:
            self._emit_view_deactivating(previous)
            self._activate_view_surfaces(self.active_view_id)
            return self.active_view_id
        return None

    def _rebind_view(self, view_id, page_id):
        record = self.views.get(view_id)
        if record is not None:
            record.page_id = page_id
            record.snapshot = None

    def _refresh_view_grid(self):
        entries = []
        for view_id in self.view_order:
            record = self.views.get(view_id)
            if record is None:
                continue
            spec = self.page_specs.get(record.page_id)
            entries.append(
                ViewGridEntry(
                    view_id=view_id,
                    title=str(spec.title) if spec is not None else "",
                    page_kind=str(spec.page_kind) if spec is not None else "",
                    scope_label=(
                        str(spec.params.get("data_scope_label") or "")
                        if spec is not None
                        else ""
                    ),
                )
            )
        self.view_grid.set_views(entries, self.active_view_id)
        for view_id in self.view_order:
            record = self.views.get(view_id)
            if record is not None:
                self.view_grid.set_snapshot(view_id, record.snapshot)

    # ------------------------------------------------------------------
    # 改名
    # ------------------------------------------------------------------
    def unique_page_title(self, base_title, exclude_page_id=None) -> str:
        """同名时追加编号；排除页面自身，重复改名不会多出无谓后缀。"""
        return unique_title_among(
            (
                spec.title
                for page_id, spec in self.page_specs.items()
                if page_id != exclude_page_id
            ),
            base_title,
        )

    def apply_page_rename(self, page_id, title) -> Optional[str]:
        """落地树内改名：去首尾空白，空名称保持原名，重名自动编号。"""
        spec = self.page_specs.get(page_id)
        if spec is None or spec.page_kind == "control_panel":
            return None
        text = str(title or "").strip()
        if not text:
            return spec.title
        return self.set_page_title(
            page_id, self.unique_page_title(text, exclude_page_id=page_id)
        )

    def _refresh_page_surfaces(self, page_id, *, notify):
        """页面展示面统一刷新：页面树、视图标题条与当前来源名称。"""
        self._rebuild_title_index()
        self._refresh_navigation_layout()
        self._refresh_view_grid()
        if notify:
            self.page_updated.emit(page_id)

    def set_page_title(self, page_id, title, *, auto=False):
        """落地页面名称：``auto=True`` 表示这是自动名称（不是用户命名）。"""
        spec = self.page_specs.get(page_id)
        if spec is None:
            return None
        text = str(title)
        if text == spec.title and spec.title_overridden != auto:
            return spec.title
        spec.title = text
        spec.title_overridden = not auto
        self._refresh_page_surfaces(page_id, notify=True)
        return spec.title

    def update_page(self, page_id: str, *, title: Optional[str] = None, params: Optional[Dict[str, Any]] = None, source_page_id: Optional[str] = None):
        spec = self.page_specs.get(page_id)
        if spec is None:
            return

        if title is not None:
            spec.title = title

        if params is not None:
            spec.params = dict(params)

        if source_page_id is not None:
            spec.source_page_id = source_page_id

        self._ensure_source_title(spec)
        # 当前页的页眉（标题 / 范围徽标）也在这条路径上刷新：单靠 activate_page
        # 会留下过期标题。
        self._refresh_page_surfaces(page_id, notify=title is not None)

    # ------------------------------------------------------------------
    # 删除
    # ------------------------------------------------------------------
    def page_delete_plan(self, page_id) -> Optional[dict]:
        """删除预案：目标、完整删除集（先子后父）、数量、保护状态与回退页。"""
        spec = self.page_specs.get(page_id)
        if spec is None:
            return None

        ordered = self._order_for_removal(self._descendant_page_ids(page_id) + [page_id])
        blocked = None
        if not spec.closeable:
            blocked = "protected_root"
        else:
            for candidate_id in ordered:
                candidate = self.page_specs.get(candidate_id)
                if candidate is None or not candidate.closeable:
                    blocked = "protected_descendant"
                    break

        parent_id = self._parent_page_id_for_id(page_id)
        return {
            "page_id": page_id,
            "title": str(spec.title),
            "ids": ordered,
            "count": len(ordered),
            "blocked": blocked,
            "current_removed": self.current_page_id in set(ordered),
            "fallback_id": parent_id if parent_id in self.page_specs else self.home_page_id,
        }

    def delete_page(self, page_id) -> bool:
        """直接删除页面及全部后代，与批量删除共用同一入口。"""
        return self.delete_pages([page_id])

    def delete_pages(self, page_ids: Sequence[str]) -> bool:
        """直接删除选中分支，跳过受保护分支；重复后代只清理一次。

        根页面（主页）可删除时，删除它等于关闭整份数据源：不在这里逐页删除，
        改由宿主走源级关闭事务。
        """
        selected = set(page_ids)
        home = self.page_specs.get(self.home_page_id) if self.home_page_id else None
        if self.home_page_id in selected and home is not None and home.closeable:
            self.source_close_requested.emit(self.home_page_id)
            return True

        removed = set()
        for page_id in self._ordered_page_ids():
            if page_id not in selected:
                continue
            plan = self.page_delete_plan(page_id)
            if plan is not None and not plan["blocked"]:
                removed.update(plan["ids"])
        if not removed:
            return False

        # 在摘掉记录前沿当前页的来源链找到最近存活祖先；多分支删除只回退一次。
        fallback_id = self.current_page_id
        visited = set()
        while fallback_id in removed and fallback_id not in visited:
            visited.add(fallback_id)
            fallback_id = self._parent_page_id_for_id(fallback_id)
        if fallback_id in removed or fallback_id not in self.page_specs:
            fallback_id = self.home_page_id

        ordered = [pid for pid in self._ordered_page_ids() if pid in removed]
        self._apply_delete(ordered, fallback_id)
        return True

    def _apply_delete(self, page_ids, fallback_id=None):
        """批量核心：先摘记录，再逐页通知，最后统一刷新并激活存活页面。"""
        removed = self._order_for_removal(
            [pid for pid in page_ids if pid in self.page_specs]
        )
        if not removed:
            return
        removed_set = set(removed)
        current_removed = self.current_page_id in removed_set

        self.activation_history = [
            pid for pid in self.activation_history if pid not in removed_set
        ]
        for page_id in removed:
            self.page_specs.pop(page_id, None)
        self._drop_from_tab_order(removed)
        self._rebuild_title_index()
        self._rebuild_children_map()

        for page_id in removed:
            self.page_closed.emit(page_id)

        # 页面没了，引用它的视图随之关闭；页面记录本身不再变化。
        self._drop_views_for_missing_pages()

        if not current_removed:
            # 当前页没动：这里不会发 page_activated，视图换主时照常补发一次聚焦通知。
            activated_view_id = self._sync_view_binding(self.current_page_id)
            if activated_view_id is not None:
                self.view_activated.emit(activated_view_id)
            self._refresh_navigation_layout()
            self.page_tree.set_current_page(self.current_page_id)
            return

        self.current_page_id = None
        target_id = fallback_id if fallback_id in self.page_specs else self.home_page_id
        if target_id in self.page_specs:
            self.activate_page(target_id)
        else:
            self._sync_view_binding(None)
            self._refresh_navigation_layout()
            self.page_tree.set_current_page(None)

    def _descendant_page_ids(self, page_id: str) -> List[str]:
        """全部后代：不依赖展开状态，被搜索隐藏的页面也算。"""
        self._rebuild_children_map()
        result: List[str] = []
        visited = set()
        stack = list(self.children_by_parent.get(page_id, []))
        while stack:
            child_id = stack.pop()
            if child_id in visited:
                continue
            visited.add(child_id)
            result.append(child_id)
            stack.extend(self.children_by_parent.get(child_id, []))
        return result

    def _depth_of(self, page_id: str) -> int:
        cursor, steps, seen = page_id, 0, set()
        while cursor is not None and cursor not in seen:
            seen.add(cursor)
            cursor = self._parent_page_id_for_id(cursor)
            steps += 1
        return steps

    def _order_for_removal(self, page_ids) -> List[str]:
        """清理顺序：深的后代先走，父页最后；同一层的保持传入顺序。"""
        return sorted(page_ids, key=self._depth_of, reverse=True)

    def close_current_page(self):
        """Ctrl+W：只关闭活动视图，不删除页面；删除只在左侧页面树里做。"""
        if self.active_view_id is not None:
            self.close_view(self.active_view_id)

    def reset_to_home(self):
        """换数据时清下来源树，保留应用级分组及其副本。"""
        home_id = self.home_page_id
        removable = [
            pid
            for pid in self._ordered_page_ids()
            if pid != home_id and self.page_specs[pid].group_id is None
        ]
        self._apply_delete(removable, home_id)
        self.source_tree_changed.emit()

        if home_id is not None and home_id in self.page_specs:
            self.activate_page(home_id)

    # ------------------------------------------------------------------
    # 查询
    # ------------------------------------------------------------------
    def current_spec(self) -> Optional[AnalysisPageSpec]:
        if self.current_page_id is None:
            return None
        return self.page_specs.get(self.current_page_id)

    def page_by_id(self, page_id: Optional[str]) -> Optional[AnalysisPageSpec]:
        if page_id is None:
            return None
        return self.page_specs.get(page_id)

    def home_spec(self) -> Optional[AnalysisPageSpec]:
        return self.page_by_id(self.home_page_id)
