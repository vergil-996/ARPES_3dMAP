# -*- coding: utf-8 -*-
"""插件管理面板：安装、启用/停用、卸载与失败恢复。

安装根目录固定为 ``%LOCALAPPDATA%\\BandScope\\extensions``，与基础软件安装目录
分离。安装、启用/停用、卸载与恢复都**重启后生效**：正在使用的文件在 Windows 上
删不掉，正在运行的插件代码也不该在半途被换掉，界面会把这一点说清楚。

面板只调用 ``PluginManager`` 的公开方法；包校验、兼容性判断、路径解析和登记表
事务都在下层完成，这里不做任何路径拼接。选中项按插件 id 定位，列表刷新重排不会
让操作落到别的插件上。

每个插件条目末尾提供设置入口：声明 ``plugin_settings`` 能力的插件由插件作者放入
自己的设置面板，点击后弹出该插件的独立设置对话框。
"""
from __future__ import annotations

import shutil
import tempfile
from pathlib import Path

from PyQt5.QtCore import QModelIndex, Qt, QThread, QUrl, pyqtSignal
from PyQt5.QtGui import QColor, QDesktopServices
from PyQt5.QtWidgets import (
    QAbstractItemView,
    QGridLayout,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QMessageBox,
    QPushButton,
    QTabWidget,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

from bandscope.ui.file_dialogs import RememberingFileDialog as QFileDialog
import bandscope.ui.theme as theme
from bandscope.extensions.catalog import (
    STATUS_INCOMPATIBLE,
    STATUS_INSTALLABLE,
    STATUS_NOT_IN_CATALOG,
    STATUS_UPDATE_AVAILABLE,
    STATUS_UP_TO_DATE,
    CatalogClient,
    CatalogError,
    CatalogMatch,
    cached_verified_at,
    match_catalog_entry,
    read_cached_catalog,
    store_cached_catalog,
)

import bandscope.ui.theme as theme
from bandscope.extensions.api import (
    CAPABILITY_PLUGIN_SETTINGS,
    DERIVED_CAPABILITIES,
    PluginCompatibilityError,
    PluginError,
)
from bandscope.extensions.plugin_manager import (
    PLUGIN_SUFFIX,
    InstallSource,
    PluginArchiveError,
    PluginManager,
    inspect_archive,
)
from bandscope.extensions.plugin_settings_dialog import PluginSettingsDialog
from bandscope.extensions.projects import ProjectError, ProjectStore
from bandscope.extensions.trial import TrialManager
from bandscope.extensions.trust import (
    SOURCE_LOCAL,
    SOURCE_OFFICIAL,
    describe_source,
    inspect_package_source,
)

PACKAGE_FILTER = f"BandScope 插件包 (*{PLUGIN_SUFFIX})"

#: 列表里每列的含义与宽度；「状态」列随面板宽度伸缩，其余列固定宽度。
COLUMNS = (
    ("名称", 200),
    ("版本", 72),
    ("状态", 230),
    ("设置", 78),
    ("操作", 350),
)
#: 状态列、设置入口列与操作列的索引；保持既有列序不变，只在末尾追加操作列。
STATUS_COLUMN = 2
SETTINGS_COLUMN = 3
ACTIONS_COLUMN = 4

#: 官方插件页的列。
CATALOG_COLUMNS = (
    ("名称", 150),
    ("版本", 90),
    ("状态", 290),
)

#: 目录来源文案。
CATALOG_SOURCE_NETWORK = "network"
CATALOG_SOURCE_CACHE = "cache"

RESTART_HINT = "安装、启用/停用或卸载后，请重启 BandScope 使设置完整生效。"

# 启动即持有强引用并连接清理，避免 shutdown 与 finished 之间出现无人持有的窗口。
_RETIRED_WORKERS = set()
_RETIRED_DOWNLOAD_DIRS = {}


def _retain_worker(thread):
    _RETIRED_WORKERS.add(thread)
    thread.finished.connect(lambda: _release_retired_worker(thread))


def _release_retired_worker(thread):
    if thread not in _RETIRED_WORKERS:
        return
    _RETIRED_WORKERS.remove(thread)
    download_dir = _RETIRED_DOWNLOAD_DIRS.pop(thread, None)
    if download_dir is not None:
        shutil.rmtree(download_dir, ignore_errors=True)
    thread.deleteLater()


def restore_target_version(record):
    """“恢复上一版本”会选中的版本；没有可恢复的版本时返回 None。

    规则与 ``plugin_store.apply_restore_requests`` 一致：失败候选不同于
    ``last_good`` 时恢复 ``last_good``；当前候选已经是 ``last_good`` 时才
    选择 ``previous_good``。
    """
    if record is None:
        return None
    if record.last_good_version and record.last_good_digest != record.digest:
        return record.last_good_version
    if record.previous_good_version and record.previous_good_digest != record.digest:
        return record.previous_good_version
    return None


def status_text(record) -> str:
    """一行状态文案：当前运行与待生效操作分开说清楚。"""
    if record.unconfirmed_reason:
        return f"条目无法确认（只读）：{record.unconfirmed_reason}"
    if record.running:
        current = record.running_version or record.version
        pending = []
        if record.version and current and record.version != current:
            pending.append(f"待重启更新至 {record.version}")
        if not record.enabled:
            pending.append("待重启停用")
        if record.pending_removal:
            pending.append("待重启卸载")
        if pending:
            return f"运行中（当前 {current}）；" + "；".join(pending)
        return "运行中"
    if record.pending_removal:
        return "待重启卸载"
    if record.load_error:
        if getattr(record, "extra", {}).get("incompatible"):
            return f"不兼容：{record.load_error}"
        return f"未加载：{record.load_error}"
    if not record.enabled:
        return "已停用"
    return "待重启加载"


class PluginManagerPanel(QWidget):
    """可嵌入设置窗口的插件管理面板：只保留「已安装」「官方插件」两页。"""

    #: 用户点击某个已安装条目上的「继续修改」时发出，携带插件 id。
    continue_authoring_requested = pyqtSignal(str)

    def __init__(
        self,
        window,
        session,
        *,
        catalog_client=None,
        catalog_client_provider=None,
        project_store=None,
        trial_manager=None,
    ):
        # 宿主只用于提示；不是 QWidget 时（测试桩）退化成无父控件。
        super().__init__(window if isinstance(window, QWidget) else None)
        self._host_window = window
        self.session = session
        self.manager: PluginManager = session.manager
        self._project_store = project_store
        self._explicit_project_store = project_store is not None
        self.trial_manager = trial_manager
        self._owned_trial_manager = None
        self.last_imported_project = None
        self.setStyleSheet(
            f"QLabel {{ color: {theme.TEXT_1}; background: transparent; }}"
            f"QTableWidget {{ color: {theme.TEXT_1}; background-color: {theme.BG_2};"
            f" gridline-color: {theme.BORDER_HEX}; border: 1px solid {theme.BORDER_HEX};"
            f" border-radius: 6px; }}"
            f"QTableWidget::item {{ padding: 2px 4px; }}"
            f"QTableWidget::item:hover {{ background-color: {theme.BG_3}; }}"
            f"QTableWidget::item:selected {{ background-color: {theme.ACCENT_SOFT};"
            f" color: {theme.TEXT_1}; }}"
            f"QHeaderView::section {{ color: {theme.TEXT_2}; background-color: {theme.BG_3};"
            f" border: none; padding: 6px; }}"
        )
        # 官方目录：后台线程取，主线程更新界面；外层容器关闭时取消。
        self.catalog_client = catalog_client
        self._catalog_client_provider = (
            catalog_client_provider if callable(catalog_client_provider) else None
        )
        if self.catalog_client is None:
            self.catalog_client = self._resolve_catalog_client() or CatalogClient()
        self._closing = False
        self._catalog = None
        self._catalog_source = ""
        self._catalog_error = ""
        self._catalog_verified_at = ""
        self._catalog_rows = []
        self._catalog_requested = False
        self._catalog_tab_index = 1
        self._settings_dialogs = {}
        self._catalog_thread = None
        self._download_thread = None
        self._download_dir = None
        self._download_client = None
        self._build_ui()
        self.refresh()
        self._load_cached_catalog()

    def _resolve_catalog_client(self):
        """按当前更新源取目录客户端；provider 不可用时退回已持有的客户端。"""
        provider = self._catalog_client_provider
        if provider is None:
            return self.catalog_client
        try:
            return provider() or self.catalog_client
        except Exception:
            return self.catalog_client

    # ------------------------------------------------------------------ UI
    def _build_ui(self):
        layout = QVBoxLayout(self)
        layout.setContentsMargins(16, 14, 16, 12)
        layout.setSpacing(10)

        self.location_label = QLabel(f"安装位置：{self.manager.root}")
        self.location_label.setStyleSheet(f"color: {theme.TEXT_3}; font-size: 11px;")
        self.location_label.setTextInteractionFlags(Qt.TextSelectableByMouse)
        layout.addWidget(self.location_label)

        top_actions = QHBoxLayout()
        top_actions.setSpacing(8)
        self.btn_open_projects = self._button(
            "打开制作目录", "secondary", self.on_open_projects_directory
        )
        self.btn_import_folder = self._button(
            "从文件夹导入", "secondary", self.on_import_folder
        )
        top_actions.addWidget(self.btn_open_projects)
        top_actions.addWidget(self.btn_import_folder)
        top_actions.addStretch(1)
        layout.addLayout(top_actions)

        self.tabs = QTabWidget(self)
        self.tabs.setStyleSheet(
            f"QTabWidget::pane {{ border: none; background: transparent; }}"
            f"QTabBar::tab {{ color: {theme.TEXT_3}; background: transparent;"
            " padding: 8px 12px; margin-right: 5px; border: none;"
            " border-bottom: 2px solid transparent; font-size: 11px; }"
            f"QTabBar::tab:hover {{ color: {theme.TEXT_1}; }}"
            f"QTabBar::tab:selected {{ color: {theme.TEXT_1};"
            f" border-bottom-color: {theme.TEXT_1}; }}"
        )
        self.tabs.addTab(self._build_installed_tab(), "已安装")
        self._catalog_tab_index = self.tabs.addTab(self._build_catalog_tab(), "官方插件")
        self.tabs.currentChanged.connect(self._on_tab_changed)
        layout.addWidget(self.tabs, 1)

        self.installed_buttons = QWidget()
        buttons = QGridLayout(self.installed_buttons)
        buttons.setContentsMargins(0, 0, 0, 0)
        buttons.setHorizontalSpacing(8)
        buttons.setVerticalSpacing(8)
        self.btn_install = self._button("安装插件…", "secondary", self.on_install)
        self.btn_toggle = self._button("启用 / 停用", "secondary", self.on_toggle)
        self.btn_uninstall = self._button("卸载", "danger", self.on_uninstall)
        self.btn_retry = self._button("重试加载", "secondary", self.on_retry)
        self.btn_restore = self._button("恢复上一版本", "secondary", self.on_restore)
        self.btn_relaunch = self._button("完成", "primary", self._close_window)
        for index, button in enumerate((
            self.btn_install,
            self.btn_toggle,
            self.btn_uninstall,
            self.btn_retry,
            self.btn_restore,
            self.btn_relaunch,
        )):
            buttons.addWidget(button, index // 3, index % 3)
        layout.addWidget(self.installed_buttons)

    def _close_window(self):
        self.window().close()

    def apply_theme(self):
        icon = theme.fluent_icon("ic_fluent_puzzle_piece_regular", 16, theme.TEXT_2)
        for table_name in ("table", "catalog_table"):
            table = getattr(self, table_name, None)
            if table is None:
                continue
            for row in range(table.rowCount()):
                item = table.item(row, 0)
                if item is not None:
                    item.setIcon(icon)

    def _build_installed_tab(self):
        page = QWidget(self)
        layout = QVBoxLayout(page)
        layout.setContentsMargins(0, 8, 0, 8)
        layout.setSpacing(10)

        self.table = QTableWidget(0, len(COLUMNS), self)
        self.table.setHorizontalHeaderLabels([name for name, _ in COLUMNS])
        self.table.verticalHeader().setVisible(False)
        self.table.verticalHeader().setDefaultSectionSize(58)
        self.table.verticalHeader().setMinimumSectionSize(48)
        self.table.setShowGrid(False)
        self.table.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.table.setSelectionMode(QAbstractItemView.SingleSelection)
        self.table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        # 选中行要立刻反映到按钮上：只在 refresh() 里更新会漏掉用户点击选择，
        # 按钮就一直停在打开面板时的「未选中」灰色状态。
        self.table.itemSelectionChanged.connect(self._update_buttons)
        header = self.table.horizontalHeader()
        header.setStretchLastSection(False)
        for index, (_, width) in enumerate(COLUMNS):
            if index == STATUS_COLUMN:
                # 状态文案最长：这一列随面板宽度伸缩，行尾的设置入口保持固定宽度。
                header.setSectionResizeMode(index, QHeaderView.Stretch)
                continue
            header.setSectionResizeMode(index, QHeaderView.Fixed)
            self.table.setColumnWidth(index, width)
        layout.addWidget(self.table, 1)

        self.details = QLabel("")
        self.details.setWordWrap(True)
        self.details.setTextInteractionFlags(Qt.TextSelectableByMouse)
        self.details.setMinimumHeight(64)
        self.details.setStyleSheet(
            f"color: {theme.TEXT_2}; font-size: 12px; background-color: {theme.BG_2};"
            f" border: 1px solid {theme.BORDER_HEX}; border-radius: 6px; padding: 8px;"
        )
        layout.addWidget(self.details)

        self.hint = QLabel("")
        self.hint.setWordWrap(True)
        self.hint.setStyleSheet(f"color: {theme.TEXT_2}; font-size: 12px;")
        layout.addWidget(self.hint)
        return page

    def _build_catalog_tab(self):
        """官方插件页：刷新目录、查看兼容结论、安装或更新。"""
        page = QWidget(self)
        layout = QVBoxLayout(page)
        layout.setContentsMargins(0, 8, 0, 8)
        layout.setSpacing(10)

        top = QHBoxLayout()
        top.setSpacing(8)
        self.btn_catalog_refresh = self._button("刷新目录", "secondary", self.on_catalog_refresh)
        top.addWidget(self.btn_catalog_refresh)
        self.catalog_status = QLabel("")
        self.catalog_status.setWordWrap(True)
        self.catalog_status.setStyleSheet(f"color: {theme.TEXT_3}; font-size: 11px;")
        top.addWidget(self.catalog_status, 1)
        layout.addLayout(top)

        self.catalog_table = QTableWidget(0, len(CATALOG_COLUMNS), self)
        self.catalog_table.setHorizontalHeaderLabels([name for name, _ in CATALOG_COLUMNS])
        self.catalog_table.verticalHeader().setVisible(False)
        self.catalog_table.verticalHeader().setDefaultSectionSize(58)
        self.catalog_table.verticalHeader().setMinimumSectionSize(48)
        self.catalog_table.setShowGrid(False)
        self.catalog_table.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.catalog_table.setSelectionMode(QAbstractItemView.SingleSelection)
        self.catalog_table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.catalog_table.itemSelectionChanged.connect(self._update_catalog_buttons)
        header = self.catalog_table.horizontalHeader()
        for index, (_, width) in enumerate(CATALOG_COLUMNS):
            header.setSectionResizeMode(index, QHeaderView.Fixed)
            self.catalog_table.setColumnWidth(index, width)
        header.setStretchLastSection(True)
        layout.addWidget(self.catalog_table, 1)

        self.catalog_details = QLabel("")
        self.catalog_details.setWordWrap(True)
        self.catalog_details.setTextInteractionFlags(Qt.TextSelectableByMouse)
        self.catalog_details.setMinimumHeight(64)
        self.catalog_details.setStyleSheet(
            f"color: {theme.TEXT_2}; font-size: 12px; background-color: {theme.BG_2};"
            f" border: 1px solid {theme.BORDER_HEX}; border-radius: 6px; padding: 8px;"
        )
        layout.addWidget(self.catalog_details)

        bottom = QHBoxLayout()
        bottom.setSpacing(8)
        self.btn_catalog_install = self._button("安装 / 更新…", "primary", self.on_catalog_install)
        bottom.addWidget(self.btn_catalog_install)
        bottom.addStretch(1)
        layout.addLayout(bottom)
        return page

    def _button(self, text, kind, slot):
        button = QPushButton(text, self)
        button.setCursor(Qt.PointingHandCursor)
        button.setMinimumHeight(32)
        theme.style_push_button(button, kind)
        button.clicked.connect(slot)
        return button

    # ------------------------------------------------------------------ 插件设置
    def _settings_manifest(self, record):
        """插件声明的清单：已加载的用会话内清单，否则只读磁盘清单（不导入代码）。"""
        manifest = getattr(record, "manifest", None)
        if manifest is not None:
            return manifest
        reader = getattr(self.manager, "installed_manifest", None)
        if not callable(reader):
            return None
        try:
            return reader(record)
        except Exception:
            return None

    def _settings_entry_state(self, record):
        """行尾设置入口的 ``(是否显示, 是否可用, 禁用原因)``。

        只有声明了 ``plugin_settings`` 能力的插件才有入口——插件作者选择是否把
        参数设置放进来。未加载的插件显示但禁用并说明原因：宿主不为未加载的插件
        导入代码，安装、启停与卸载仍然重启后生效。
        """
        manifest = self._settings_manifest(record)
        if manifest is None:
            return (False, False, "")
        capabilities = set(getattr(manifest, "capabilities", ()) or ())
        if CAPABILITY_PLUGIN_SETTINGS not in capabilities:
            return (False, False, "")
        lifecycle = getattr(self.session, "plugin_lifecycle", None)
        if callable(lifecycle):
            kind, reason = lifecycle(str(record.plugin_id))
            if kind in ("replacing", "exiting"):
                return (True, False, reason)
        if self.manager.registry_error and getattr(record, "origin", "") != "sandbox":
            return (True, False, "插件登记表异常，当前只读。")
        if record.unconfirmed_reason:
            return (True, False, f"条目无法确认（只读）：{record.unconfirmed_reason}")
        if record.pending_removal:
            return (True, False, "已登记卸载，重启后移除。")
        if getattr(record, "ready", False):
            return (True, True, "")
        if not record.enabled:
            return (True, False, "已停用，重启后生效。")
        if record.load_error:
            return (True, False, f"未加载：{record.load_error}")
        return (True, False, "重启加载完成后可用。")


    # ------------------------------------------------------------------ 制作工程入口与来源
    def _store(self) -> ProjectStore:
        if self._project_store is None:
            root = getattr(self.manager, "root", None)
            self._project_store = ProjectStore(
                extension_root=Path(root) if root else None
            )
        return self._project_store

    def _associated_source(self, plugin_id, record):
        try:
            return self._store().local_source_for(str(plugin_id), record)
        except Exception:
            return None

    def _source_marker(self, record) -> str:
        source = dict(getattr(record, "source", {}) or {})
        if source.get("kind") == SOURCE_OFFICIAL and source.get("verified"):
            return "官方"
        if self._associated_source(record.plugin_id, record) is not None:
            return "Agent 制作"
        return "本地导入"

    def install_location(self, plugin_id):
        record = self.manager.record(str(plugin_id))
        root = Path(self.manager.root)
        if record is not None and getattr(record, "path", ""):
            candidate = root / record.path
            if candidate.exists():
                return candidate
        candidate = root / "installed" / str(plugin_id)
        if candidate.exists():
            return candidate
        return root if root.exists() else None

    def open_install_location(self, plugin_id) -> bool:
        target = self.install_location(plugin_id)
        if target is None:
            self._report("无法打开存放位置", "找不到该插件的已安装内容目录。")
            return False
        QDesktopServices.openUrl(QUrl.fromLocalFile(str(target)))
        return True

    def open_source_location(self, plugin_id) -> bool:
        record = self.manager.record(str(plugin_id))
        source = (
            self._associated_source(plugin_id, record)
            if record is not None
            else None
        )
        if source is None or not Path(source).is_dir():
            self._report("无法打开源码位置", "没有确认关联到本机制作源码。")
            return False
        QDesktopServices.openUrl(QUrl.fromLocalFile(str(source)))
        return True

    def continue_authoring(self, plugin_id) -> None:
        self.continue_authoring_requested.emit(str(plugin_id))

    def projects_directory(self):
        return self._store().root

    def open_projects_directory(self):
        directory = self._store().root
        try:
            directory.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            self._report("无法打开制作目录", f"{type(exc).__name__}: {exc}")
            return None
        QDesktopServices.openUrl(QUrl.fromLocalFile(str(directory)))
        return directory

    def on_open_projects_directory(self):
        return self.open_projects_directory()

    def on_import_folder(self):
        if self._closing:
            return None
        directory = QFileDialog.getExistingDirectory(self, "选择包含 plugin.json 的插件源码目录", "")
        if not directory:
            return None
        return self.import_project_folder(directory)

    def import_project_folder(self, directory):
        """从文件夹导入工程到制作目录，并让用户选择试用、继续修改或关闭。"""
        try:
            info = self._store().import_folder(Path(directory))
        except ProjectError as exc:
            if exc.code == "conflict" and exc.kind == "exists":
                plugin_id = exc.plugin_id or (
                    exc.existing.plugin_id if exc.existing is not None else ""
                )
                if not self.confirm_continue_existing(exc.existing, plugin_id):
                    return None
                try:
                    info = self._store().get(plugin_id)
                except ProjectError as inner:
                    self._report("导入未完成", str(inner))
                    return None
                return self._offer_imported_project(info)
            self._report("导入失败", str(exc))
            return None
        except Exception as exc:
            self._report("导入失败", f"{type(exc).__name__}: {exc}")
            return None
        return self._offer_imported_project(info)

    def confirm_continue_existing(self, info, plugin_id="") -> bool:
        box = QMessageBox(self)
        box.setWindowTitle("工程已存在")
        box.setIcon(QMessageBox.Question)
        label = getattr(info, "name", "") or plugin_id
        box.setText(f"制作目录中已存在工程「{label}」{getattr(info, 'version', '')}".strip())
        box.setInformativeText(
            "不会覆盖已有源码，也不会改动插件 ID。是否继续打开已有作品？"
        )
        accept = box.addButton("继续已有作品", QMessageBox.AcceptRole)
        cancel = box.addButton("取消", QMessageBox.RejectRole)
        box.setDefaultButton(cancel)
        box.setEscapeButton(cancel)
        box.exec_()
        return box.clickedButton() is accept

    def _offer_imported_project(self, info):
        self.last_imported_project = info
        choice = self.offer_imported_project(info)
        if choice == "trial":
            self.trial_project(str(info.plugin_id))
        elif choice == "continue":
            self.continue_authoring(str(info.plugin_id))
        return info

    def offer_imported_project(self, info) -> str:
        box = QMessageBox(self)
        box.setWindowTitle("导入插件工程")
        box.setIcon(QMessageBox.Information)
        box.setText(f"「{info.name}」{info.version} 已保存到插件制作目录。")
        box.setInformativeText(
            f"插件 ID：{info.plugin_id}\n制作目录：{info.path}\n\n"
            "可以立即在本窗口试用（仅本次有效、不会安装），"
            "或转到插件制作继续对话修改。"
        )
        trial = box.addButton("试用", QMessageBox.AcceptRole)
        continue_button = box.addButton("继续修改", QMessageBox.ActionRole)
        close = box.addButton("关闭", QMessageBox.RejectRole)
        box.setDefaultButton(continue_button)
        box.setEscapeButton(close)
        box.exec_()
        clicked = box.clickedButton()
        if clicked is trial:
            return "trial"
        if clicked is continue_button:
            return "continue"
        return "close"

    def _trial_manager(self):
        if self.trial_manager is not None:
            return self.trial_manager
        session = self.session
        if not callable(getattr(session, "replace_instance", None)):
            return None
        if getattr(session, "manager", None) is None:
            return None
        if self._owned_trial_manager is None:
            self._owned_trial_manager = TrialManager(session, self._store())
        return self._owned_trial_manager

    def trial_project(self, plugin_id):
        manager = self._trial_manager()
        if manager is None:
            self._report("无法试用", "当前面板没有可用的插件会话，不能热加载。")
            return None
        result = manager.load(str(plugin_id), confirm=self.confirm_project_trial)
        if result.state == "loaded":
            self._report(
                "已热加载",
                result.message
                + "\n关闭主窗口后失效；需要长期使用请安装或导出插件。",
                warning=False,
            )
        elif result.state == "rejected":
            if "未确认" in result.message or "确认过程" in result.message:
                return result
            self._report("试用未加载", result.message)
        else:
            self._report("试用未加载", result.message)
        return result

    def confirm_project_trial(self, revision) -> bool:
        info = revision.manifest
        dialog = QMessageBox(self)
        dialog.setWindowTitle("确认运行可信源码")
        dialog.setIcon(QMessageBox.Warning)
        dialog.setTextFormat(Qt.PlainText)
        dialog.setText(f"在本窗口试用「{info.name}」{info.version}（{info.plugin_id}）？")
        dialog.setInformativeText(
            f"{revision.directory}\n修订 {revision.digest[:16]}\n\n"
            "这会在 BandScope 进程内直接运行 Python 代码，可访问你的文件和网络。"
            "试用仅在本窗口有效，不会写入安装登记表；请先审阅本次源码。"
        )
        dialog.setDetailedText(
            f"SHA-256\n{revision.digest}\n\n声明能力\n" + "\n".join(info.capabilities)
        )
        allow = dialog.addButton("信任并运行", QMessageBox.AcceptRole)
        cancel = dialog.addButton("取消", QMessageBox.RejectRole)
        dialog.setDefaultButton(cancel)
        dialog.setEscapeButton(cancel)
        try:
            dialog.exec_()
            return dialog.clickedButton() is allow
        finally:
            dialog.deleteLater()

    def _action_button(self, plugin_id, action):
        row = self._row_for_plugin(str(plugin_id))
        if row < 0:
            return None
        widget = self.table.cellWidget(row, ACTIONS_COLUMN)
        if widget is None:
            return None
        for button in widget.findChildren(QPushButton):
            if button.property("action") == action:
                return button
        return None

    def _clear_action_widgets(self):
        for row in range(self.table.rowCount()):
            if self.table.cellWidget(row, ACTIONS_COLUMN) is not None:
                self.table.setCellWidget(row, ACTIONS_COLUMN, None)

    def _install_action_buttons(self, row, record):
        plugin_id = str(record.plugin_id)
        container = QWidget(self.table)
        layout = QHBoxLayout(container)
        layout.setContentsMargins(2, 2, 2, 2)
        layout.setSpacing(4)
        open_button = self._button(
            "打开存放位置",
            "secondary",
            lambda _checked=False, pid=plugin_id: self.open_install_location(pid),
        )
        open_button.setProperty("pluginId", plugin_id)
        open_button.setProperty("action", "open_location")
        target = self.install_location(plugin_id)
        open_button.setEnabled(target is not None)
        if target is not None:
            open_button.setToolTip(str(target))
        layout.addWidget(open_button)
        source_path = self._associated_source(plugin_id, record)
        if source_path is not None:
            source_button = self._button(
                "打开源码位置",
                "secondary",
                lambda _checked=False, pid=plugin_id: self.open_source_location(pid),
            )
            source_button.setProperty("pluginId", plugin_id)
            source_button.setProperty("action", "open_source")
            source_button.setToolTip(str(source_path))
            layout.addWidget(source_button)
            continue_button = self._button(
                "继续修改",
                "secondary",
                lambda _checked=False, pid=plugin_id: self.continue_authoring(pid),
            )
            continue_button.setProperty("pluginId", plugin_id)
            continue_button.setProperty("action", "continue_authoring")
            layout.addWidget(continue_button)
        layout.addStretch(1)
        self.table.setCellWidget(row, ACTIONS_COLUMN, container)

    def _clear_settings_buttons(self):
        """摘掉旧的行内设置按钮，交给 Qt 释放，避免刷新后残留上一轮的控件。"""
        for row in range(self.table.rowCount()):
            if self.table.cellWidget(row, SETTINGS_COLUMN) is None:
                continue
            self.table.setCellWidget(row, SETTINGS_COLUMN, None)

    def _install_settings_button(self, row, record):
        """在行尾放设置入口；插件没有声明设置能力时这一行不放按钮。"""
        visible, enabled, reason = self._settings_entry_state(record)
        if not visible:
            return
        plugin_id = str(record.plugin_id)
        button = self._button(
            "设置",
            "secondary",
            lambda _checked=False, pid=plugin_id: self.open_plugin_settings(pid),
        )
        button.setProperty("pluginId", plugin_id)
        button.setEnabled(bool(enabled))
        if reason:
            button.setToolTip(reason)
        self.table.setCellWidget(row, SETTINGS_COLUMN, button)

    def _row_for_plugin(self, plugin_id):
        for row in range(self.table.rowCount()):
            item = self.table.item(row, 0)
            if item is not None and item.data(Qt.UserRole) == plugin_id:
                return row
        return -1

    def open_plugin_settings(self, plugin_id):
        """打开该插件的设置对话框；同一插件同时只开一个，面板不可用时不弹窗。"""
        plugin_id = str(plugin_id)
        existing = self._settings_dialogs.get(plugin_id)
        if existing is not None:
            try:
                existing.show()
                existing.raise_()
                existing.activateWindow()
                return existing
            except RuntimeError:
                self._settings_dialogs.pop(plugin_id, None)
        row = self._row_for_plugin(plugin_id)
        if row >= 0:
            self.table.selectRow(row)
        record = self.manager.record(plugin_id)
        manifest = self._settings_manifest(record) if record is not None else None
        title = plugin_id
        derived = False
        if manifest is not None:
            title = str(getattr(manifest, "name", "") or plugin_id)
            derived = set(DERIVED_CAPABILITIES).issubset(
                set(getattr(manifest, "capabilities", ()) or ())
            )
        try:
            # 先按保存的默认值复位插件内部状态，面板按它构建。
            self.session.restore_plugin_settings(plugin_id)
            panel = self.session.create_settings_panel(plugin_id)
        except Exception:
            panel = None
        if panel is None:
            # 创建失败的原因已经记在会话诊断里（见 session.errors()）。
            reason = self._session_errors().get(plugin_id) or "该插件没有提供设置界面。"
            self._report("无法打开插件设置", reason)
            return None
        dialog = PluginSettingsDialog(
            self, self.session, plugin_id, panel=panel, title=title, derived=derived
        )
        self._settings_dialogs[plugin_id] = dialog
        dialog.show()
        return dialog

    def _forget_settings_dialog(self, plugin_id, dialog=None):
        """摘掉该插件的设置对话框；给出 ``dialog`` 时只摘它自己。

        旧窗口的延迟关闭事件按插件 ID 找窗口：没有这层核对，它会把新窗口从表里忘掉。
        """
        key = str(plugin_id)
        if dialog is not None and self._settings_dialogs.get(key) is not dialog:
            return
        self._settings_dialogs.pop(key, None)

    def _close_settings_dialogs(self):
        """关闭全部插件设置对话框并释放面板；可重复调用。"""
        for plugin_id, dialog in list(self._settings_dialogs.items()):
            self._settings_dialogs.pop(plugin_id, None)
            try:
                dialog.close()
            except RuntimeError:
                pass

    # ------------------------------------------------------------------ 数据
    def refresh(self, *, select=None):
        previous = self._selected_plugin_id()
        records = [r for r in self.manager.plugins() if getattr(r, "origin", "installed") == "installed"]
        self.table.blockSignals(True)
        self._clear_settings_buttons()
        self._clear_action_widgets()
        self.table.setRowCount(len(records))
        for row, record in enumerate(records):
            base_name = record.manifest.name if record.manifest else (record.plugin_id)
            name_item = QTableWidgetItem(
                f"{base_name}（{self._source_marker(record)}）"
            )
            # 名称项保存插件 id：刷新重排后按 id 恢复选择，操作也按 id 定位，
            # 不依赖易变的行号。
            name_item.setData(Qt.UserRole, record.plugin_id)
            name_item.setIcon(theme.fluent_icon("ic_fluent_puzzle_piece_regular", 16, theme.TEXT_2))
            self.table.setItem(row, 0, name_item)
            self.table.setItem(row, 1, QTableWidgetItem(record.version or "—"))
            status = QTableWidgetItem(status_text(record))
            if record.unconfirmed_reason:
                status.setForeground(QColor(theme.TEXT_3))
            elif record.load_error and record.enabled and not record.running:
                status.setForeground(QColor(theme.DANGER))
            elif record.pending_removal or record.restore_pending or record.failed_candidate:
                status.setForeground(QColor(theme.WARNING))
            self.table.setItem(row, 2, status)
            self._install_settings_button(row, record)
            self._install_action_buttons(row, record)
        target = select if select is not None else previous
        if target is not None:
            for row, record in enumerate(records):
                if record.plugin_id == target:
                    self.table.selectRow(row)
                    break
        self.table.blockSignals(False)
        self.table.resizeRowsToContents()
        self._update_hint(bool(records))
        self._update_buttons()

    def _update_hint(self, has_records):
        if self.manager.registry_error:
            self.hint.setStyleSheet(f"color: {theme.DANGER}; font-size: 12px;")
            self.hint.setText(
                f"插件登记表异常：{self.manager.registry_error} "
                "当前为只读模式，修复前不能安装或修改插件。"
            )
            return
        self.hint.setStyleSheet(f"color: {theme.TEXT_2}; font-size: 12px;")
        parts = []
        if getattr(self.manager, "cleanup_deferred", False):
            parts.append(
                "检测到另一个 BandScope 实例正在运行：待执行的卸载与清理已推迟，"
                "关闭其他窗口后重启即可执行。"
            )
        if has_records:
            parts.append(
                RESTART_HINT
                + "扩展只改变显示效果，不修改原始数据、色阶与导出的数值。"
            )
        else:
            parts.append(
                "尚未安装任何插件。从项目 Release 下载与当前主程序匹配的插件包，"
                "点「安装插件…」安装，重启后生效。"
            )
        self.hint.setText(" ".join(parts))

    def _update_buttons(self):
        record = self.selected_record()
        read_only = bool(self.manager.registry_error)
        usable = (
            record is not None
            and not read_only
            and not record.unconfirmed_reason
        )
        pending = bool(record is not None and record.pending_removal)
        self.btn_install.setEnabled(not read_only)
        self.btn_toggle.setEnabled(usable and not pending)
        self.btn_uninstall.setEnabled(usable and not pending)
        self.btn_retry.setEnabled(
            usable and not pending and record.failed_candidate is not None
        )
        self.btn_restore.setEnabled(
            usable and not pending and restore_target_version(record) is not None
        )
        enabled = bool(record is not None and record.enabled)
        self.btn_toggle.setText("停用" if enabled else "启用")
        self._update_details(record)

    def _update_details(self, record):
        if record is None:
            self.details.setText("选中一个插件查看详情。")
            return
        lines = []
        if record.running:
            lines.append(f"当前运行：{record.running_version or record.version}")
        if record.version:
            lines.append(f"期望版本（重启后）：{record.version}")
        if record.last_good_version:
            lines.append(f"上次成功：{record.last_good_version}")
        if record.previous_good_version:
            lines.append(f"可回退版本：{record.previous_good_version}")
        if record.pending_removal:
            lines.append("已登记卸载：下次启动时移除。")
        if record.restore_pending:
            lines.append("已登记恢复上一版本：重启后执行。")
        if record.failed_candidate:
            lines.append(
                f"失败候选 {record.failed_candidate.get('version', '?')}："
                f"{record.failed_candidate.get('message', '')}"
            )
        if record.last_operation_error:
            lines.append(f"最近操作错误：{record.last_operation_error}")
        session_error = self._session_errors().get(record.plugin_id)
        if session_error:
            lines.append(f"运行期错误：{session_error}")
        source = record.source or {}
        if source:
            lines.append(f"来源：{describe_source(source)}")
        self.details.setText("\n".join(lines) if lines else "没有更多信息。")

    def _session_errors(self):
        errors = getattr(self.session, "errors", None)
        if callable(errors):
            try:
                return dict(errors() or {})
            except Exception:
                return {}
        return {}

    def _selected_plugin_id(self):
        row = self.table.currentRow()
        if not 0 <= row < self.table.rowCount():
            return None
        # 只认真正被选中的行：currentRow 可以被程序单独移动（清空选择、刷新后
        # 行数变少），而卸载不可撤销，不该在「什么都没选中」时可用。
        if not self.table.selectionModel().isRowSelected(row, QModelIndex()):
            return None
        item = self.table.item(row, 0)
        if item is None:
            return None
        return item.data(Qt.UserRole)

    def selected_record(self):
        plugin_id = self._selected_plugin_id()
        if plugin_id is None:
            return None
        # 按 id 定位记录，行序变化不会把操作落到别的插件上。
        return self.manager.record(plugin_id)

    # ------------------------------------------------------------------ 操作
    def on_install(self):
        if self.manager.registry_error:
            self._report("插件管理不可用", self.manager.registry_error)
            return
        path, _ = QFileDialog.getOpenFileName(self, "安装插件包", "", PACKAGE_FILTER)
        if not path:
            return
        try:
            manifest, _prefix = inspect_archive(Path(path))
        except PluginArchiveError as exc:
            self._report("插件包不合规范", str(exc))
            return
        except PluginError as exc:
            self._report("安装失败", str(exc))
            return
        except Exception as exc:
            self._report("安装失败", f"{type(exc).__name__}: {exc}")
            return

        existing = self.manager.record(manifest.plugin_id)
        if getattr(existing, "origin", "") == "sandbox":
            self._report("插件 ID 冲突", "请先结束同 ID 插件的本地试用，再安装正式插件包。")
            return
        if existing is not None and existing.pending_removal:
            if not self._confirm_cancel_uninstall(manifest):
                return
        source = self._resolve_install_source(Path(path), manifest, existing)
        if source is None:
            return
        try:
            installed = self.manager.install(path, source=source)
        except PluginArchiveError as exc:
            self._report("插件包不合规范", str(exc))
            return
        except PluginCompatibilityError as exc:
            self._report("插件不兼容", str(exc))
            return
        except PluginError as exc:
            self._report("安装失败", str(exc))
            return
        except Exception as exc:
            # 兜底：这个槽由按钮直接触发，未捕获异常会结束整个进程。压缩包损坏、
            # 加密包、磁盘错误都可能抛出 PluginError 之外的异常。
            self._report("安装失败", f"{type(exc).__name__}: {exc}")
            return
        # 只登记候选，不加载：新装的插件要等重启才生效。
        self.refresh(select=installed.plugin_id)
        self._report(
            "安装完成",
            f"「{installed.name}」{installed.version} 已安装。\n重启 BandScope 后生效。",
            warning=False,
        )

    def _resolve_install_source(self, path, manifest, existing):
        """确定本次安装的来源，并按需向用户确认；取消返回 None。

        来源判定只看内置公钥的验签结果：签名有效是官方，没有签名是本地未验证，
        有签名但验不过直接拒绝（不降级）。安装事务里会再验一次，这里只是为了
        在提交前把选择交给用户。
        """
        detected = inspect_package_source(path)
        if detected.rejected:
            self._report("插件包签名校验失败", detected.reason)
            return None
        if detected.verified:
            return InstallSource(kind=SOURCE_OFFICIAL)
        downgrade = bool(
            existing is not None
            and existing.source.get("kind") == SOURCE_OFFICIAL
            and existing.source.get("verified")
        )
        if not self._confirm_unverified(manifest, existing, downgrade=downgrade):
            return None
        return InstallSource(
            kind=SOURCE_LOCAL,
            accepted_unverified=True,
            accepted_downgrade=downgrade,
        )

    def _confirm_unverified(self, manifest, existing, *, downgrade: bool) -> bool:
        """未签名包的安装确认；默认取消，替换官方来源时文案更重。"""
        box = QMessageBox(self)
        box.setWindowTitle("安装未验证的插件包")
        if downgrade:
            box.setIcon(QMessageBox.Critical)
            box.setText(f"「{manifest.name}」将替换官方已验证的插件。")
            box.setInformativeText(
                "当前安装的来源是官方已验证"
                f"（{existing.source.get('key_id') or '内置密钥'}）。\n"
                "继续安装会把来源换成未验证的本地包，之后不再视为官方来源。\n"
                "默认取消。"
            )
        else:
            box.setIcon(QMessageBox.Warning)
            box.setText(f"「{manifest.name}」{manifest.version} 没有官方签名。")
            box.setInformativeText(
                "无法确认该插件包的来源与完整性，安装后不会显示为官方已验证。\n"
                "默认取消。"
            )
        accept = box.addButton("仍要安装", QMessageBox.DestructiveRole)
        cancel = box.addButton("取消", QMessageBox.RejectRole)
        box.setDefaultButton(cancel)
        box.setEscapeButton(cancel)
        box.exec_()
        return box.clickedButton() is accept

    def _confirm_cancel_uninstall(self, manifest) -> bool:
        confirm = QMessageBox(self)
        confirm.setIcon(QMessageBox.Question)
        confirm.setWindowTitle("撤销卸载")
        confirm.setText(
            f"「{manifest.name}」已有待执行的卸载请求。"
        )
        confirm.setInformativeText("重新安装将撤销该卸载请求，是否继续？")
        confirm.setStandardButtons(QMessageBox.Yes | QMessageBox.No)
        confirm.setDefaultButton(QMessageBox.No)
        return confirm.exec_() == QMessageBox.Yes

    def on_toggle(self):
        record = self.selected_record()
        if record is None or record.unconfirmed_reason or record.pending_removal:
            return
        target = not record.enabled
        try:
            self.manager.set_enabled(record.plugin_id, target)
        except PluginError as exc:
            self._report("操作失败", str(exc))
            return
        self._report(
            "需要重启",
            f"已{'启用' if target else '停用'}，重启 BandScope 后生效。",
            warning=False,
        )
        self.refresh()

    def on_uninstall(self):
        record = self.selected_record()
        if record is None or record.unconfirmed_reason or record.pending_removal:
            return
        name = record.manifest.name if record.manifest else record.plugin_id
        confirm = QMessageBox(self)
        confirm.setIcon(QMessageBox.Question)
        confirm.setWindowTitle("卸载插件")
        confirm.setText(f"要卸载「{name}」吗？")
        confirm.setInformativeText("卸载将在下次启动 BandScope 时执行。")
        confirm.setStandardButtons(QMessageBox.Yes | QMessageBox.No)
        confirm.setDefaultButton(QMessageBox.No)
        if confirm.exec_() != QMessageBox.Yes:
            return
        try:
            self.manager.note_removal(record.plugin_id)
        except PluginError as exc:
            self._report("卸载失败", str(exc))
            return
        self._report(
            "需要重启",
            f"「{name}」将在下次启动时移除。",
            warning=False,
        )
        self.refresh()

    def on_retry(self):
        record = self.selected_record()
        if record is None or record.unconfirmed_reason or record.pending_removal:
            return
        if record.failed_candidate is None:
            return
        try:
            self.manager.retry_load(record.plugin_id)
        except PluginError as exc:
            self._report("操作失败", str(exc))
            return
        self._report(
            "需要重启",
            f"已登记重试加载「{record.plugin_id}」，重启 BandScope 后执行。",
            warning=False,
        )
        self.refresh()

    def on_restore(self):
        record = self.selected_record()
        if record is None or record.unconfirmed_reason or record.pending_removal:
            return
        target = restore_target_version(record)
        if target is None:
            return
        try:
            self.manager.request_restore(record.plugin_id)
        except PluginError as exc:
            self._report("操作失败", str(exc))
            return
        self._report(
            "需要重启",
            f"已登记恢复「{record.plugin_id}」到 {target}，重启 BandScope 后执行。",
            warning=False,
        )
        self.refresh()

    def _report(self, title, text, *, warning=True):
        # 主窗口的 _show_message 走非模态 Toast；测试桩或精简宿主没有这个方法时
        # 回退到模态对话框。
        show = getattr(self._host_window, "_show_message", None)
        if callable(show):
            show(title, text, QMessageBox.Warning if warning else QMessageBox.Information)
            return
        box = QMessageBox(self)
        box.setIcon(QMessageBox.Warning if warning else QMessageBox.Information)
        box.setWindowTitle(title)
        box.setText(text)
        box.exec_()

    # ------------------------------------------------------------------ 官方目录
    def _worker_is_current(self, attribute):
        sender = self.sender()
        return not self._closing and (
            not isinstance(sender, QThread) or sender is getattr(self, attribute)
        )

    def _load_cached_catalog(self):
        """开面板时先用缓存填一遍：断网也能浏览上次验证通过的目录。"""
        cached = read_cached_catalog()
        if cached is None:
            self._render_catalog()
            return
        self._catalog = cached
        self._catalog_source = CATALOG_SOURCE_CACHE
        self._catalog_verified_at = cached_verified_at()
        self._render_catalog()

    def _on_tab_changed(self, index):
        """打开官方页时后台取一次目录；两页都显示安装位置与已安装操作栏。"""
        self.installed_buttons.setVisible(True)
        self.location_label.setVisible(True)
        if index != self._catalog_tab_index or self._catalog_requested:
            return
        self._catalog_requested = True
        self._start_catalog_fetch()

    def on_catalog_refresh(self):
        self._catalog_requested = True
        self._start_catalog_fetch()

    def _start_catalog_fetch(self):
        if self._closing:
            return
        thread = self._catalog_thread
        if thread is not None and thread.isRunning():
            return
        self._catalog_error = ""
        self.btn_catalog_refresh.setEnabled(False)
        self.catalog_status.setText("正在获取官方目录…")
        thread = _CatalogFetchThread(self._resolve_catalog_client(), self)
        thread.completed.connect(self._on_catalog_fetched)
        thread.failed.connect(self._on_catalog_failed)
        thread.finished.connect(self._on_catalog_thread_finished)
        self._catalog_thread = thread
        _retain_worker(thread)
        thread.start()

    def _on_catalog_fetched(self, fetched):
        if not self._worker_is_current("_catalog_thread"):
            return
        stored = store_cached_catalog(
            fetched.catalog,
            fetched.payload,
            fetched.signature,
            verified_at=fetched.verified_at,
        )
        self._catalog = fetched.catalog
        self._catalog_source = CATALOG_SOURCE_NETWORK
        self._catalog_verified_at = fetched.verified_at
        self._catalog_error = ""
        if not stored:
            self._catalog_error = (
                "获取到的目录修订号低于本机已接受的版本，已保留较新的缓存。"
            )
        self._render_catalog()

    def _on_catalog_failed(self, message):
        if not self._worker_is_current("_catalog_thread"):
            return
        self._catalog_error = message
        # 取新目录失败不影响浏览缓存；但若本机没有任何可用目录，就不能安装。
        self._render_catalog()

    def _on_catalog_thread_finished(self):
        thread = self.sender()
        if not isinstance(thread, QThread):
            thread = self._catalog_thread
        if thread is self._catalog_thread:
            self._catalog_thread = None
            self.btn_catalog_refresh.setEnabled(True)

    def _installed_record(self, plugin_id):
        record = self.manager.record(plugin_id)
        return record if getattr(record, "origin", "installed") == "installed" else None

    def _render_catalog(self):
        """按目录与已安装状态重画官方页表格与说明。"""
        catalog = self._catalog
        rows = []
        if catalog is not None:
            installed = {record.plugin_id: record for record in self.manager.plugins()
                         if getattr(record, "origin", "installed") == "installed"}
            plugin_ids = sorted({entry.plugin_id for entry in catalog.entries} | set(installed))
            for plugin_id in plugin_ids:
                record = installed.get(plugin_id)
                match = match_catalog_entry(
                    catalog,
                    plugin_id,
                    installed_version=(record.version if record is not None else ""),
                    app_version=catalog.host_version,
                )
                rows.append((plugin_id, match, record))
        self._catalog_rows = rows

        previous = self._selected_catalog_plugin_id()
        self.catalog_table.blockSignals(True)
        self.catalog_table.setRowCount(len(rows))
        for row, (plugin_id, match, record) in enumerate(rows):
            entry = match.entry
            name = ""
            if entry is not None:
                name = entry.name
            elif record is not None and record.manifest is not None:
                name = record.manifest.name
            name_item = QTableWidgetItem(name or plugin_id)
            name_item.setData(Qt.UserRole, plugin_id)
            name_item.setIcon(theme.fluent_icon("ic_fluent_puzzle_piece_regular", 16, theme.TEXT_2))
            self.catalog_table.setItem(row, 0, name_item)
            self.catalog_table.setItem(row, 1, QTableWidgetItem(entry.version if entry else "—"))
            status = QTableWidgetItem(_catalog_status_text(match, record))
            if match.status == STATUS_INCOMPATIBLE:
                status.setForeground(QColor(theme.DANGER))
            elif match.status in (STATUS_INSTALLABLE, STATUS_UPDATE_AVAILABLE):
                status.setForeground(QColor(theme.ACCENT))
            self.catalog_table.setItem(row, 2, status)
        # 刷新（含取目录后重画）按 id 恢复选中：行序变化不会把操作落到别的插件上。
        if previous is not None:
            for row, (plugin_id, _match, _record) in enumerate(rows):
                if plugin_id == previous:
                    self.catalog_table.selectRow(row)
                    break
        self.catalog_table.blockSignals(False)
        self.catalog_table.resizeRowsToContents()
        # 先写状态行再刷新按钮/详情：状态行会把详情区重置成占位文案，顺序反了会
        # 把刚选中的那行说明冲掉。
        self._update_catalog_status()
        self._update_catalog_buttons()

    def _catalog_source_label(self) -> str:
        """当前目录来源的展示名；替身客户端没有这个属性时留空。"""
        return str(getattr(self._resolve_catalog_client(), "source_label", "") or "")

    def _update_catalog_status(self):
        label = self._catalog_source_label()
        source_text = f"；来源 {label}" if label else ""
        if self._catalog is None:
            text = "尚未获取官方目录。"
            if self._catalog_error:
                text = f"无法获取官方目录：{self._catalog_error}"
                if label == "MatElab":
                    text += "（如未登录 MatElab，请到「设置 → 应用管理 → 更新设置」设置账号）"
            self.catalog_status.setText(text)
            return
        if self._catalog_source == CATALOG_SOURCE_NETWORK:
            prefix = "目录已更新"
        else:
            prefix = "离线：显示上次验证通过的缓存"
        stamp = f"（{self._catalog_verified_at}）" if self._catalog_verified_at else ""
        text = f"{prefix}{stamp}；目标宿主 {self._catalog.host_version}{source_text}。"
        if self._catalog_error:
            text += f" {self._catalog_error}"
        self.catalog_status.setText(text)
        self.catalog_details.setText("选中一行查看说明。")

    def _selected_catalog_plugin_id(self):
        row = self.catalog_table.currentRow()
        if not 0 <= row < len(self._catalog_rows):
            return None
        if not self.catalog_table.selectionModel().isRowSelected(row, QModelIndex()):
            return None
        item = self.catalog_table.item(row, 0)
        return item.data(Qt.UserRole) if item is not None else None

    def selected_catalog_row(self):
        plugin_id = self._selected_catalog_plugin_id()
        for entry in self._catalog_rows:
            if entry[0] == plugin_id:
                return entry
        return None

    def _update_catalog_buttons(self):
        row = self.selected_catalog_row()
        match = row[1] if row is not None else None
        self.btn_catalog_install.setEnabled(bool(match is not None and match.can_install))
        self.btn_catalog_install.setText(
            "更新…" if match is not None and match.status == STATUS_UPDATE_AVAILABLE else "安装…"
        )
        self._update_catalog_details(row)

    def _update_catalog_details(self, row):
        if row is None:
            self.catalog_details.setText("选中一个插件查看官方目录说明。")
            return
        plugin_id, match, record = row
        lines = []
        if match.entry is not None:
            entry = match.entry
            lines.append(f"{entry.name} {entry.version}")
            lines.append(f"应用范围：{entry.requires_app}；接口版本 {entry.api_version}")
            lines.append(f"接口能力：{'、'.join(entry.capabilities) or '（无）'}")
            lines.append("来源：官方目录（已签名）" if entry.signed else "来源：官方目录（未签名，需确认）")
            if entry.notes:
                lines.append(entry.notes)
        if record is not None:
            lines.append(f"本机已安装：{record.version or '—'}")
        if match.reason:
            lines.append(match.reason)
        self.catalog_details.setText("\n".join(lines))

    def on_catalog_install(self):
        row = self.selected_catalog_row()
        if row is None:
            return
        plugin_id, match, record = row
        entry = match.entry
        if entry is None or not match.can_install:
            return
        if getattr(self.manager.record(plugin_id), "origin", "") == "sandbox":
            self._report("插件 ID 冲突", "请先结束同 ID 插件的本地试用，再安装正式插件。")
            return
        if not self._confirm_catalog_install(entry, record):
            return
        self._start_package_download(entry)

    def _confirm_catalog_install(self, entry, record) -> bool:
        """在线安装前的确认：来源、当前版本与目标版本都要说清楚。"""
        box = QMessageBox(self)
        box.setWindowTitle("从官方目录安装")
        box.setIcon(QMessageBox.Information if entry.signed else QMessageBox.Warning)
        current = record.version if record is not None else "未安装"
        box.setText(f"「{entry.name}」{current} → {entry.version}")
        lines = [
            "来源：官方目录（已签名）" if entry.signed else "来源：官方目录（未签名，将按未验证来源安装）",
        ]
        if record is not None and record.source and record.source.get("kind") != SOURCE_OFFICIAL:
            # 本地/历史来源换成官方来源属于来源转换，必须显式确认。
            lines.append("安装后会更换为官方来源；原来源设置不再保留。")
        if entry.notes:
            lines.append(entry.notes)
        box.setInformativeText("\n".join(lines))
        accept = box.addButton("下载并安装", QMessageBox.AcceptRole)
        cancel = box.addButton("取消", QMessageBox.RejectRole)
        box.setDefaultButton(accept)
        box.setEscapeButton(cancel)
        box.exec_()
        return box.clickedButton() is accept

    def _start_package_download(self, entry):
        if self._closing:
            return
        thread = self._download_thread
        if thread is not None and thread.isRunning():
            self._report("下载进行中", "已有插件包正在下载，请稍候。")
            return
        if self._download_dir is None:
            self._download_dir = Path(tempfile.mkdtemp(prefix="bandscope-plugin-"))
        self.btn_catalog_install.setEnabled(False)
        self.catalog_status.setText(f"正在下载 {entry.package.name}…")
        client = self._resolve_catalog_client()
        self._download_client = client
        thread = _PackageDownloadThread(client, entry, self._download_dir, self)
        thread.progress_changed.connect(self._on_download_progress)
        thread.completed.connect(self._on_download_completed)
        thread.failed.connect(self._on_download_failed)
        thread.finished.connect(self._on_download_thread_finished)
        self._download_thread = thread
        _retain_worker(thread)
        thread.start()

    def _on_download_progress(self, received, total):
        if not self._worker_is_current("_download_thread"):
            return
        if total:
            text = f"正在下载插件包… {received / (1024 ** 2):.1f} / {total / (1024 ** 2):.1f} MiB"
        else:
            text = f"正在下载插件包… {received / (1024 ** 2):.1f} MiB"
        self.catalog_status.setText(text)

    def _on_download_completed(self, package):
        if not self._worker_is_current("_download_thread"):
            return
        entry = package.entry
        client = self._download_client or self.catalog_client
        source = client.install_source(entry, verified=package.verified)
        try:
            installed = self.manager.install(package.path, source=source)
        except PluginArchiveError as exc:
            self._report("插件包不合规范", str(exc))
            return
        except PluginCompatibilityError as exc:
            self._report("插件不兼容", str(exc))
            return
        except PluginError as exc:
            self._report("安装失败", str(exc))
            return
        except Exception as exc:
            self._report("安装失败", f"{type(exc).__name__}: {exc}")
            return
        self.refresh(select=installed.plugin_id)
        self._render_catalog()
        self._report(
            "安装完成",
            f"「{installed.name}」{installed.version} 已从官方目录安装。\n"
            "重启 BandScope 后生效。",
            warning=False,
        )

    def _on_download_failed(self, message):
        if not self._worker_is_current("_download_thread"):
            return
        if message != "下载已取消。":
            self._report("下载失败", message)
        self._render_catalog()

    def _on_download_thread_finished(self):
        thread = self.sender()
        if not isinstance(thread, QThread):
            thread = self._download_thread
        if thread is self._download_thread:
            self._download_thread = None
            self._update_catalog_buttons()

    def on_source_changed(self):
        """更新源已改变：摘掉在途线程，丢弃旧源结果，回到缓存并按需重取。"""
        self._detach_workers()
        self._catalog_requested = False
        self._catalog_error = ""
        self._catalog = None
        self._catalog_source = ""
        self._catalog_verified_at = ""
        self._load_cached_catalog()
        self.btn_catalog_refresh.setEnabled(True)
        if self.tabs.currentIndex() == self._catalog_tab_index:
            self._catalog_requested = True
            self._start_catalog_fetch()

    def _detach_workers(self):
        """摘下在途的取目录与下载线程：结果信号已断开，旧源迟到的结果不会落地。"""
        catalog_thread = self._catalog_thread
        download_thread = self._download_thread
        self._catalog_thread = None
        self._download_thread = None
        self._download_client = None
        download_dir = self._download_dir
        self._download_dir = None
        if (
            download_thread is not None
            and download_thread in _RETIRED_WORKERS
            and download_dir is not None
        ):
            _RETIRED_DOWNLOAD_DIRS[download_thread] = download_dir
        if catalog_thread is not None:
            self._stop_worker(catalog_thread, 0)
        if download_thread is not None:
            self._stop_worker(download_thread, 0)

    # ------------------------------------------------------------------ 生命周期
    @staticmethod
    def _disconnect_worker(thread):
        # finished 必须保留：模块级强引用与对象释放只由这一条路径处理。
        for name in ("completed", "failed", "progress_changed"):
            signal = getattr(thread, name, None)
            if signal is None:
                continue
            try:
                signal.disconnect()
            except (TypeError, RuntimeError):
                pass

    def _stop_worker(self, thread, wait_ms):
        self._disconnect_worker(thread)
        if thread.isRunning():
            # 网络调用可能尚未返回。退休对象已有强引用与 finished 清理，这里只
            # 脱离面板父对象并协作式取消，不强制终止正在写文件的下载线程。
            thread.setParent(None)
            thread.requestInterruption()
            thread.wait(wait_ms)
            return thread.isRunning()
        return False

    def end_trials(self) -> None:
        """主窗口关闭时结束本面板自己发起的临时试用；不删除源码，不动已安装副本。"""
        manager = self._owned_trial_manager
        self._owned_trial_manager = None
        if manager is not None:
            manager.shutdown()

    def shutdown(self, wait_ms: int = 2000) -> None:
        """释放短期资源；可重复调用，面板再次显示后可继续使用。

        目录与下载线程采用协作式取消和有界等待，不关闭 ``PluginSession``。
        """
        self._closing = True
        wait_ms = max(0, int(wait_ms))
        catalog_thread = self._catalog_thread
        download_thread = self._download_thread
        self._catalog_thread = None
        self._download_thread = None
        download_dir = self._download_dir
        self._download_dir = None
        if download_thread in _RETIRED_WORKERS and download_dir is not None:
            _RETIRED_DOWNLOAD_DIRS[download_thread] = download_dir
        if catalog_thread is not None:
            self._stop_worker(catalog_thread, wait_ms)
        if download_thread is not None:
            self._stop_worker(download_thread, wait_ms)
        if download_dir is not None:
            shutil.rmtree(download_dir, ignore_errors=True)
        self._catalog_requested = False
        self._close_settings_dialogs()
        self.btn_catalog_refresh.setEnabled(True)

    # ------------------------------------------------------------------ 事件
    def showEvent(self, event):
        self._closing = False
        self.refresh()
        if self.tabs.currentIndex() == self._catalog_tab_index and not self._catalog_requested:
            self._catalog_requested = True
            self._start_catalog_fetch()
        super().showEvent(event)

    def changeEvent(self, event):
        from PyQt5.QtCore import QEvent

        if event.type() == QEvent.ActivationChange and self.isActiveWindow():
            self.refresh()
        super().changeEvent(event)

    def closeEvent(self, event):
        self.shutdown()
        super().closeEvent(event)


def _catalog_status_text(match, record) -> str:
    """官方页一行的状态文案：把“为什么不能装”直接写出来。"""
    if match.status == STATUS_UPDATE_AVAILABLE:
        return f"可更新：{record.version if record else '—'} → {match.entry.version}"
    if match.status == STATUS_INSTALLABLE:
        if match.reason:
            return f"可安装：{match.entry.version}（{match.reason}）"
        return f"可安装：{match.entry.version}"
    if match.status == STATUS_UP_TO_DATE:
        return f"已是最新（{match.installed_version or '—'}）"
    if match.status == STATUS_INCOMPATIBLE:
        return f"不兼容：{match.reason}"
    if match.status == STATUS_NOT_IN_CATALOG:
        return "官方目录中没有此插件（可能是本地安装或历史包）。"
    return "无法确认。"


class _CatalogFetchThread(QThread):
    """后台取目录：网络与验签都不在界面线程做。"""

    completed = pyqtSignal(object)
    failed = pyqtSignal(str)

    def __init__(self, client, parent=None):
        super().__init__(parent)
        self.client = client

    def run(self):
        try:
            fetched = self.client.fetch_catalog()
        except Exception as exc:
            self.failed.emit(str(exc))
            return
        self.completed.emit(fetched)


class _PackageDownloadThread(QThread):
    """后台下载插件包；取消是协作式的，取消后不留下半截文件。"""

    progress_changed = pyqtSignal(object, object)
    completed = pyqtSignal(object)
    failed = pyqtSignal(str)

    def __init__(self, client, entry, destination, parent=None):
        super().__init__(parent)
        self.client = client
        self.entry = entry
        self.destination = destination

    def _report(self, received, total):
        self.progress_changed.emit(received, total)

    def run(self):
        try:
            package = self.client.download_package(
                self.entry,
                self.destination,
                progress=self._report,
                cancelled=self.isInterruptionRequested,
            )
        except Exception as exc:
            self.failed.emit(str(exc))
            return
        if self.isInterruptionRequested():
            self.failed.emit("下载已取消。")
            return
        self.completed.emit(package)
