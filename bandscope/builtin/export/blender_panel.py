# -*- coding: utf-8 -*-
"""独立 Blender 工程导出面板；冻结在 GUI 线程，数组与外部进程在 worker。"""
from __future__ import annotations

import datetime
from pathlib import Path
import sys
import threading
import uuid

from PyQt5.QtCore import QObject, QRunnable, Qt, QThreadPool, QUrl, pyqtSignal, pyqtSlot
from PyQt5.QtGui import QDesktopServices, QPixmap
from PyQt5.QtWidgets import (
    QApplication, QCheckBox, QComboBox, QFileDialog, QGridLayout, QGroupBox, QHBoxLayout,
    QInputDialog, QLabel, QLineEdit, QMessageBox, QProgressBar, QPushButton, QTreeWidget,
    QTreeWidgetItem, QVBoxLayout, QWidget,
)

import bandscope.ui.theme as theme
from bandscope.core.blender_recipe import blender_sidecar_path
from bandscope.builtin.export.blender_batch import capture_blender_snapshots, list_blender_pages
from bandscope.builtin.export.blender_export import (
    BLENDER_PATH_SETTING, BlenderExportCancelled, assets_path_for, blender_version,
    detect_blender, remember_blender_path,
)
from bandscope.builtin.export.blender_index import BlenderProjectIndexStore
from bandscope.builtin.export.blender_index_dialog import FloatingBubbleHost
from bandscope.builtin.export.blender_jobs import BlenderProjectExportJob
from bandscope.exporting.blender_project import (
    PRESET_KEYS, PRESET_LABELS, BlenderProjectRequest,
)
from bandscope.exporting.blender_volume import (
    VOLUME_MODE_EMISSION, VOLUME_MODE_HYBRID_LIT, VOLUME_MODE_LABELS,
)
from bandscope.exporting.publication_export import safe_filename
from bandscope.contracts.services import CORE_SHELL


class _ContextSettings:
    """把 2.0 PluginSettingsStore 适配为 Blender 探测使用的 settings 接口。"""

    def __init__(self, store):
        self._store = store

    @staticmethod
    def _key(key):
        return "blender_path" if key == BLENDER_PATH_SETTING else str(key)

    def _read(self, key, default):
        name = self._key(key)
        getter = getattr(self._store, "get", None)
        if callable(getter):
            return getter(name, default)
        reader = getattr(self._store, "value", None)
        if callable(reader):
            return reader(name, default)
        return default

    def _write(self, key, value):
        name = self._key(key)
        setter = getattr(self._store, "set", None)
        if callable(setter):
            setter(name, value)
            return
        writer = getattr(self._store, "setValue", None)
        if callable(writer):
            writer(name, value)

    def value(self, key, default=None, type=None):
        result = self._read(key, default)
        if type is not None and result is not None:
            try:
                return type(result)
            except (TypeError, ValueError):
                return default
        return result

    def setValue(self, key, value):
        self._write(key, value)

    def get(self, key, default=None):
        return self._read(key, default)

    def set(self, key, value):
        self._write(key, value)


def context_settings(ctx):
    """经公开契约读取插件设置存储；不访问宿主私有字段。"""
    if ctx is None:
        return None
    getter = getattr(ctx, "settings_store", None)
    if not callable(getter):
        return None
    try:
        store = getter()
    except Exception:
        return None
    if store is None:
        return None
    return _ContextSettings(store)


def notify_context(ctx, level, message):
    """经 core.shell 公开契约发送提示；没有 shell 时仅记录日志。"""
    shell = None
    getter = getattr(ctx, "get_service", None)
    if callable(getter):
        try:
            shell = getter(CORE_SHELL, required=False)
        except Exception:
            shell = None
    show = getattr(shell, "show_toast", None) if shell is not None else None
    if callable(show):
        try:
            show(str(level), str(message))
            return
        except Exception:
            pass
    logger = getattr(ctx, "logger", None)
    if logger is not None:
        try:
            logger.info("%s", message)
        except Exception:
            pass


class _BlenderTaskSignals(QObject):
    progress = pyqtSignal(int, str)
    succeeded = pyqtSignal(object)
    failed = pyqtSignal(str, bool)


class _BlenderTask(QRunnable):
    def __init__(self, job):
        super().__init__()
        self.job = job
        self.signals = _BlenderTaskSignals()

    @pyqtSlot()
    def run(self):
        try:
            result = self.job.run()
        except BlenderExportCancelled as exc:
            self.signals.failed.emit(str(exc), True)
        except Exception as exc:
            self.signals.failed.emit(f"{type(exc).__name__}: {exc}", False)
        else:
            self.signals.succeeded.emit(result)


class BlenderExportPanel(QWidget):
    busyChanged = pyqtSignal(bool)
    availabilityChanged = pyqtSignal()
    exportSucceeded = pyqtSignal(str)

    def __init__(self, ctx=None, parent=None, *, index_store=None):
        super().__init__(parent)
        self._ctx = ctx
        self.settings = context_settings(ctx)
        self.index_store = index_store if index_store is not None else BlenderProjectIndexStore(ctx=ctx)
        self.snapshot = None
        self._legacy_snapshots = []
        self.output_path = None
        self._task = None
        self._freezing = False
        self._cancel_event = None
        self._detection_valid = False
        self._tree_updating = False
        self._bubbles = FloatingBubbleHost(self)
        self._build_ui()
        self.apply_theme()
        self.refresh_detection(check_version=False)
        self.refresh_pages()
        self.refresh_index_groups(preserve_selection=False)

    def _build_ui(self):
        layout = QVBoxLayout(self)
        layout.setContentsMargins(4, 4, 4, 4)
        layout.setSpacing(8)
        self.source_label = QLabel("选择要导出的数据源与 3D 页面")
        self.source_label.setWordWrap(True)
        layout.addWidget(self.source_label)
        self.captured_label = QLabel("导出前会提交当前编辑，逐页等待精确结果并冻结；后台任务不再读取活动窗口。")
        self.captured_label.setWordWrap(True)
        self.captured_label.setStyleSheet(f"color: {theme.TEXT_2}; font-size: 11px;")
        layout.addWidget(self.captured_label)

        body = QHBoxLayout()
        self.page_tree = QTreeWidget()
        self.page_tree.setHeaderLabels(["数据源 / 3D 页面"])
        self.page_tree.setMinimumWidth(330)
        self.page_tree.itemChanged.connect(self._on_tree_item_changed)
        body.addWidget(self.page_tree, 3)
        right = QVBoxLayout()
        self.reference_label = QLabel("参考缩略图\n（不是 Blender 渲染预览）")
        self.reference_label.setAlignment(Qt.AlignCenter)
        self.reference_label.setMinimumHeight(150)
        self.reference_label.setMaximumHeight(180)
        self.reference_label.setStyleSheet(
            f"background-color: {theme.BG_1}; border: 1px solid {theme.BORDER_HEX};"
            f"border-radius: 8px; color: {theme.TEXT_2}; padding: 8px;"
        )
        right.addWidget(self.reference_label, 1)
        self.reference_note = QLabel("缩略图仅核对冻结状态，不是 Blender 渲染预览。")
        self.reference_note.setWordWrap(True)
        self.reference_note.setStyleSheet(f"color: {theme.TEXT_3}; font-size: 11px;")
        right.addWidget(self.reference_note)
        appearance = QGroupBox("数据体外观（应用于所有选中页面）")
        appearance_layout = QVBoxLayout(appearance)
        self.volume_mode_combo = QComboBox()
        self.volume_mode_combo.addItem(
            VOLUME_MODE_LABELS[VOLUME_MODE_EMISSION], VOLUME_MODE_EMISSION,
        )
        self.volume_mode_combo.addItem(
            VOLUME_MODE_LABELS[VOLUME_MODE_HYBRID_LIT], VOLUME_MODE_HYBRID_LIT,
        )
        appearance_layout.addWidget(self.volume_mode_combo)
        appearance_note = QLabel(
            "自发光保持原有外观；柔和受光以散射为主并保留少量自发光，自动创建三盏灯。"
            "材质参数和灯光请在 Blender 内调整；缩略图不模拟 Blender 灯光。"
        )
        self.appearance_note = appearance_note
        appearance_note.setWordWrap(True)
        appearance_note.setStyleSheet(f"color: {theme.TEXT_3}; font-size: 11px;")
        appearance_layout.addWidget(appearance_note)
        right.addWidget(appearance)
        presets = QGroupBox("工程级共享预设（多视图仅生成一组）")
        preset_grid = QGridLayout(presets)
        self.preset_checks = {}
        for index, key in enumerate(PRESET_KEYS):
            check = QCheckBox(PRESET_LABELS[key])
            check.setChecked(True)
            self.preset_checks[key] = check
            preset_grid.addWidget(check, index // 2, index % 2)
        right.addWidget(presets)

        index_box = QGroupBox("索引分组（导出时登记，可多选；不选则置于根目录）")
        index_layout = QVBoxLayout(index_box)
        index_layout.setContentsMargins(8, 6, 8, 6)
        index_layout.setSpacing(6)
        self.index_group_tree = QTreeWidget()
        self.index_group_tree.setObjectName("blender_export_index_groups")
        self.index_group_tree.setHeaderHidden(True)
        self.index_group_tree.setMinimumHeight(88)
        self.index_group_tree.setMaximumHeight(130)
        self.index_group_tree.setIndentation(16)
        self.index_group_tree.itemSelectionChanged.connect(self._sync_index_group_buttons)
        index_layout.addWidget(self.index_group_tree)
        index_actions = QHBoxLayout()
        index_actions.setSpacing(6)
        self.new_index_group_button = QPushButton("新建分组")
        self.new_index_group_button.setObjectName("blender_export_new_group_btn")
        self.new_index_group_button.setFixedHeight(26)
        self.new_index_group_button.clicked.connect(self._on_create_index_group)
        self.delete_index_group_button = QPushButton("删除分组")
        self.delete_index_group_button.setObjectName("blender_export_del_group_btn")
        self.delete_index_group_button.setFixedHeight(26)
        self.delete_index_group_button.setEnabled(False)
        self.delete_index_group_button.clicked.connect(self._on_delete_index_group)
        for btn in (self.new_index_group_button, self.delete_index_group_button):
            theme.style_push_button(btn, "secondary")
            index_actions.addWidget(btn)
        index_actions.addStretch(1)
        index_layout.addLayout(index_actions)
        right.addWidget(index_box)

        body.addLayout(right, 2)
        layout.addLayout(body, 1)

        path_row = QHBoxLayout()
        path_row.addWidget(QLabel("Blender 路径"))
        self.path_edit = QLineEdit()
        self.path_edit.setPlaceholderText("选择 blender.exe；路径可包含空格和中文")
        self.path_edit.textChanged.connect(self._on_path_changed)
        path_row.addWidget(self.path_edit, 1)
        self.browse_button = QPushButton("手动选择…")
        self.browse_button.clicked.connect(self._browse)
        path_row.addWidget(self.browse_button)
        self.detect_button = QPushButton("重新检测")
        self.detect_button.clicked.connect(lambda: self.refresh_detection(check_version=True))
        path_row.addWidget(self.detect_button)
        layout.addLayout(path_row)
        for button in (self.browse_button, self.detect_button):
            button.setFixedHeight(28)
            theme.style_push_button(button, "secondary")
        self.detection_label = QLabel("")
        self.detection_label.setWordWrap(True)
        self.detection_label.setStyleSheet(f"color: {theme.TEXT_2}; font-size: 11px;")
        layout.addWidget(self.detection_label)
        install = QLabel()
        self.install_label = install
        install.setOpenExternalLinks(True)
        install.setWordWrap(True)
        install.setText(self._install_link_html())
        install.setStyleSheet(f"color: {theme.TEXT_3}; font-size: 11px;")
        layout.addWidget(install)
        assets_note = QLabel("输出为 名称.blend + 名称.assets/，可选名称.blend.bsview.json。移动或分享时请携带整套文件。")
        self.assets_note = assets_note
        assets_note.setWordWrap(True)
        assets_note.setStyleSheet(f"color: {theme.TEXT_2}; font-size: 11px;")
        layout.addWidget(assets_note)
        self.save_recipe_check = QCheckBox("同时保存复现文件")
        self.save_recipe_check.setToolTip("保存逐页科学配方、显示状态和本次 Blender 导出设置；不包含原始数据或本机路径。")
        saved_recipe = True
        if self.settings is not None:
            saved_recipe = bool(self.settings.get("blender_save_recipe", True))
        self.save_recipe_check.setChecked(saved_recipe)
        self.save_recipe_check.toggled.connect(self._on_save_recipe_changed)
        layout.addWidget(self.save_recipe_check)

        self.progress_bar = QProgressBar()
        self.progress_bar.setRange(0, 100)
        self.progress_bar.setValue(0)
        layout.addWidget(self.progress_bar)
        self.status_label = QLabel("勾选 3D 页面并选择 Blender 后即可导出。")
        self.status_label.setWordWrap(True)
        self.status_label.setStyleSheet(f"color: {theme.TEXT_2}; font-size: 11px;")
        layout.addWidget(self.status_label)
        actions = QHBoxLayout()
        self.cancel_button = QPushButton("取消导出")
        self.cancel_button.clicked.connect(self.cancel)
        self.cancel_button.setEnabled(False)
        self.open_project_button = QPushButton("打开工程")
        self.open_project_button.clicked.connect(self.open_project)
        self.open_folder_button = QPushButton("打开文件夹")
        self.open_folder_button.clicked.connect(self.open_folder)
        self.open_project_button.hide()
        self.open_folder_button.hide()
        for button in (self.cancel_button, self.open_project_button, self.open_folder_button):
            button.setFixedHeight(28)
            theme.style_push_button(button, "secondary")
            actions.addWidget(button)
        actions.addStretch(1)
        layout.addLayout(actions)

    @staticmethod
    def _install_link_html():
        return (
            f'未安装时请从 <a href="https://www.blender.org/download/" style="color: {theme.TEXT_1};">'
            'Blender 官网</a>安装；BandScope 不会自动安装软件。'
        )

    def apply_theme(self):
        self.captured_label.setStyleSheet(f"color: {theme.TEXT_2}; font-size: 11px;")
        self.reference_label.setStyleSheet(
            f"background-color: {theme.BG_1}; border: 1px solid {theme.BORDER_HEX};"
            f"border-radius: 8px; color: {theme.TEXT_2}; padding: 8px;"
        )
        self.reference_note.setStyleSheet(f"color: {theme.TEXT_3}; font-size: 11px;")
        self.appearance_note.setStyleSheet(f"color: {theme.TEXT_3}; font-size: 11px;")
        self.detection_label.setStyleSheet(f"color: {theme.TEXT_2}; font-size: 11px;")
        self.install_label.setText(self._install_link_html())
        self.install_label.setStyleSheet(f"color: {theme.TEXT_3}; font-size: 11px;")
        self.assets_note.setStyleSheet(f"color: {theme.TEXT_2}; font-size: 11px;")
        self.status_label.setStyleSheet(f"color: {theme.TEXT_2}; font-size: 11px;")
        self.index_group_tree.setStyleSheet(
            f"#blender_export_index_groups {{"
            f"  background-color: {theme.BG_1};"
            f"  border: 1px solid {theme.BORDER_HEX};"
            f"  border-radius: {theme.R_S}px;"
            f"  color: {theme.TEXT_1};"
            f"}}"
            f"#blender_export_index_groups::item:selected {{"
            f"  background-color: {theme.BG_4};"
            f"  color: {theme.TEXT_1};"
            f"}}"
        )
        for btn in (self.new_index_group_button, self.delete_index_group_button):
            theme.style_push_button(btn, "secondary")
        self._bubbles.apply_theme()

    def selected_index_group_ids(self):
        result = []
        stack = [self.index_group_tree.topLevelItem(i) for i in range(self.index_group_tree.topLevelItemCount())]
        while stack:
            item = stack.pop(0)
            if item is None:
                continue
            gid = str(item.data(0, Qt.UserRole) or "").strip()
            if gid and item.checkState(0) == Qt.Checked and gid not in result:
                result.append(gid)
            for i in range(item.childCount()):
                stack.append(item.child(i))
        return result

    def refresh_index_groups(self, *, preserve_selection=True, reload_store=True):
        selected = set(self.selected_index_group_ids()) if preserve_selection else set()
        if reload_store:
            self.index_store.reload()
        self.index_group_tree.clear()

        def populate(parent_widget, parent_gid=""):
            for group in self.index_store.child_groups(parent_gid):
                gid = group["id"]
                item = QTreeWidgetItem([group["name"]])
                item.setFlags(item.flags() | Qt.ItemIsUserCheckable | Qt.ItemIsSelectable | Qt.ItemIsEnabled)
                item.setData(0, Qt.UserRole, gid)
                item.setCheckState(0, Qt.Checked if gid in selected else Qt.Unchecked)
                if parent_widget is self.index_group_tree:
                    self.index_group_tree.addTopLevelItem(item)
                else:
                    parent_widget.addChild(item)
                populate(item, gid)
                item.setExpanded(True)

        populate(self.index_group_tree, "")
        self._sync_index_group_buttons()

    def _current_index_group_id(self):
        items = self.index_group_tree.selectedItems()
        if len(items) != 1:
            return ""
        return str(items[0].data(0, Qt.UserRole) or "").strip()

    def _sync_index_group_buttons(self):
        self.delete_index_group_button.setEnabled(
            not self.busy and bool(self._current_index_group_id())
        )

    def _on_create_index_group(self):
        parent_id = self._current_index_group_id()
        title = "新建子分组" if parent_id else "新建索引分组"
        prompt = (
            f"在「{self.index_store.group_path(parent_id)}」下新建子分组："
            if parent_id else "输入新分组名称："
        )
        name, ok = QInputDialog.getText(self, title, prompt)
        if not ok or not name.strip():
            return
        group = self.index_store.create_group(name.strip(), parent_id=parent_id)
        if group is None:
            self._bubbles.show_bubble("分组创建失败。", "warning", 3000)
            return
        selected = set(self.selected_index_group_ids())
        selected.add(group["id"])
        self.refresh_index_groups(preserve_selection=False, reload_store=False)
        stack = [self.index_group_tree.topLevelItem(i) for i in range(self.index_group_tree.topLevelItemCount())]
        while stack:
            item = stack.pop()
            if item is None:
                continue
            if item.data(0, Qt.UserRole) in selected:
                item.setCheckState(0, Qt.Checked)
            for idx in range(item.childCount()):
                stack.append(item.child(idx))
        self._bubbles.show_bubble(
            f"已创建分组「{self.index_store.group_path(group['id'])}」并已勾选。",
            "success",
            3000,
        )

    def _on_delete_index_group(self):
        gid = self._current_index_group_id()
        if not gid:
            return
        group = self.index_store.get_group(gid)
        if group is None:
            return
        answer = QMessageBox.question(
            self,
            "删除分组",
            f"确定删除分组「{self.index_store.group_path(gid)}」吗？\n\n"
            "其内部子分组与无其他归属的工程索引将全部释放至根目录。\n"
            "磁盘上的 Blender 工程文件不会被删除。",
            QMessageBox.Yes | QMessageBox.Cancel,
            QMessageBox.Cancel,
        )
        if answer != QMessageBox.Yes:
            return
        result = self.index_store.delete_group(gid)
        if not result.deleted:
            return
        self.refresh_index_groups(preserve_selection=True, reload_store=False)
        self._bubbles.show_bubble(
            f"已删除分组「{group['name']}」：内部索引已释放至根目录，磁盘上的 Blender 工程未删除。",
            "info",
            4200,
        )

    @property
    def busy(self):
        return self._task is not None or self._freezing

    @property
    def can_export(self):
        return bool(
            not self.busy and self.selected_keys() and self._detection_valid
            and self.path_edit.text().strip() and Path(self.path_edit.text().strip()).is_file()
        )

    def selected_keys(self):
        if self._legacy_snapshots:
            return [("legacy", self.snapshot.snapshot_id)]
        result = []
        for source_index in range(self.page_tree.topLevelItemCount()):
            source = self.page_tree.topLevelItem(source_index)
            for page_index in range(source.childCount()):
                item = source.child(page_index)
                if item.checkState(0) == Qt.Checked:
                    result.append(tuple(item.data(0, Qt.UserRole)))
        return result

    def selected_presets(self):
        return {key: self.preset_checks[key].isChecked() for key in PRESET_KEYS}

    def selected_volume_mode(self):
        return str(self.volume_mode_combo.currentData())

    def _on_save_recipe_changed(self, checked):
        if self.settings is not None:
            self.settings.set("blender_save_recipe", bool(checked))

    def apply_recipe_settings(self, settings, selections):
        index = self.volume_mode_combo.findData((settings.get("volume_shading") or {}).get("mode"))
        self.volume_mode_combo.setCurrentIndex(max(0, index))
        for key, check in self.preset_checks.items():
            check.setChecked(bool((settings.get("presets") or {}).get(key, True)))
        self.save_recipe_check.setChecked(True)
        self.refresh_pages()
        wanted = {tuple(key) for key in selections}
        self._tree_updating = True
        try:
            for source_index in range(self.page_tree.topLevelItemCount()):
                source = self.page_tree.topLevelItem(source_index)
                for page_index in range(source.childCount()):
                    item = source.child(page_index)
                    item.setCheckState(
                        0, Qt.Checked if tuple(item.data(0, Qt.UserRole)) in wanted else Qt.Unchecked,
                    )
        finally:
            self._tree_updating = False
        self._sync_selection_label()
        self.availabilityChanged.emit()

    def refresh_pages(self):
        if self.busy:
            return
        previous = set(self.selected_keys())
        had_pages = self.page_tree.topLevelItemCount() > 0
        candidates = list_blender_pages(self._ctx)
        self._legacy_snapshots = []
        self.snapshot = None
        self._tree_updating = True
        self.page_tree.clear()
        try:
            by_source = {}
            for candidate in candidates:
                by_source.setdefault((candidate.session_id, candidate.source_title), []).append(candidate)
            for (session_id, source_title), pages in by_source.items():
                source = QTreeWidgetItem([source_title])
                source.setFlags(source.flags() | Qt.ItemIsUserCheckable | Qt.ItemIsAutoTristate)
                source.setCheckState(0, Qt.Unchecked)
                source.setData(0, Qt.UserRole + 1, session_id)
                self.page_tree.addTopLevelItem(source)
                for candidate in pages:
                    item = QTreeWidgetItem([candidate.page_title])
                    item.setFlags(item.flags() | Qt.ItemIsUserCheckable)
                    item.setData(0, Qt.UserRole, candidate.key)
                    checked = candidate.key in previous if had_pages else candidate.current
                    item.setCheckState(0, Qt.Checked if checked else Qt.Unchecked)
                    source.addChild(item)
                source.setExpanded(True)
        finally:
            self._tree_updating = False
        self._sync_selection_label()
        self.availabilityChanged.emit()

    def _on_tree_item_changed(self, item, _column):
        if self._tree_updating:
            return
        self._tree_updating = True
        try:
            if item.childCount() and item.checkState(0) != Qt.PartiallyChecked:
                state = item.checkState(0)
                for index in range(item.childCount()):
                    item.child(index).setCheckState(0, state)
        finally:
            self._tree_updating = False
        self._sync_selection_label()
        self.availabilityChanged.emit()

    def _sync_selection_label(self):
        count = len(self.selected_keys())
        self.source_label.setText(f"已选择 {count} 个 3D 页面；按页面树顺序沿世界 X 方向排列。")
        if not count:
            self.status_label.setText("空选择不能导出；请勾选至少一个有效 3D 页面。")

    def set_snapshot(self, snapshot):
        """首版测试/调用兼容：把一个已冻结快照作为单条目来源。"""
        self.snapshot = snapshot
        self._legacy_snapshots = [snapshot] if snapshot is not None else []
        self.page_tree.clear()
        if snapshot is None:
            self.source_label.setText("尚未冻结 3D 视图")
            self.captured_label.clear()
        else:
            self.source_label.setText(f"数据来源：{snapshot.source_desc}")
            self.captured_label.setText(f"冻结时间：{snapshot.captured_at}")
        self.reference_label.setText("正在生成参考缩略图…\n（不是 Blender 渲染预览）")
        self.reference_label.setPixmap(QPixmap())
        self.output_path = None
        self.open_project_button.hide()
        self.open_folder_button.hide()
        self.progress_bar.setValue(0)
        self.availabilityChanged.emit()

    def set_reference_pixmap(self, pixmap):
        if pixmap is None or pixmap.isNull():
            return
        scaled = pixmap.scaled(300, 160, Qt.KeepAspectRatio, Qt.SmoothTransformation)
        self.reference_label.setPixmap(scaled)

    def _update_reference(self, snapshots):
        """用首个冻结条目生成参考图；与后续工程任务使用同一份快照。"""
        import io
        from bandscope.exporting.publication_export import committed_style_for, output_options_for
        from bandscope.exporting.publication_renderers import background_kwargs, render_snapshot

        snapshot = snapshots[0]
        style, overrides = committed_style_for(self.settings, "3d")
        options = output_options_for(self.settings, "3d")
        figure = render_snapshot(snapshot, style, overrides, options, dpi=80)
        try:
            buffer = io.BytesIO()
            figure.savefig(buffer, format="png", dpi=int(figure.get_dpi()), **background_kwargs(options, figure))
            payload = buffer.getvalue()
        finally:
            figure.clear()
        pixmap = QPixmap()
        if not pixmap.loadFromData(payload):
            raise RuntimeError("冻结参考缩略图无法解码。")
        self.snapshot = snapshot
        self.set_reference_pixmap(pixmap)

    def _on_path_changed(self):
        self.output_path = None
        self.open_project_button.hide()
        self.open_folder_button.hide()
        path = self.path_edit.text().strip()
        self._detection_valid = bool(path and Path(path).is_file())
        if path and not Path(path).is_file():
            self.detection_label.setText("路径不存在；请手动选择 blender.exe，或重新自动检测。")
        else:
            self.detection_label.setText("已选择可执行文件；开始导出时检查版本、OpenVDB、NumPy 和体积节点。")
        self.availabilityChanged.emit()

    def refresh_detection(self, check_version=True):
        path = detect_blender(self.settings, self.path_edit.text().strip())
        if path is None:
            self._detection_valid = False
            self.detection_label.setText("未检测到 Blender。可手动选择 blender.exe；未检测到时不能开始导出。")
            self.availabilityChanged.emit()
            return False
        self.path_edit.setText(str(path))
        remember_blender_path(self.settings, path)
        if check_version:
            try:
                version = blender_version(path)
            except Exception as exc:
                self._detection_valid = False
                self.detection_label.setText(f"Blender 检测失败：{exc}")
                self.availabilityChanged.emit()
                return False
            self.detection_label.setText(f"已检测到 Blender {version}；导出前还会检查 OpenVDB 与体积材质能力。")
        else:
            self.detection_label.setText("已检测到 Blender 可执行文件；导出前检查版本与必要能力。")
        self._detection_valid = True
        self.availabilityChanged.emit()
        return True

    def _browse(self):
        path, _selected = QFileDialog.getOpenFileName(
            self, "选择 Blender 可执行文件", self.path_edit.text() or str(Path.home()),
            "Blender (blender.exe);;所有文件 (*)",
        )
        if not path:
            return
        self.path_edit.setText(path)
        remember_blender_path(self.settings, path)
        self.refresh_detection(check_version=True)

    def _default_output_directory(self):
        return self.output_path.parent if self.output_path is not None else Path.cwd()

    def _default_stem(self):
        if self.snapshot is not None:
            return safe_filename(self.snapshot.source_page_title)
        keys = self.selected_keys()
        if keys:
            for candidate in list_blender_pages(self._ctx):
                if candidate.key == keys[0]:
                    return safe_filename(candidate.display_title)
        return "BandScope-Blender"

    def _freeze_selected(self, cancel_event, selections=None):
        if self._legacy_snapshots:
            return list(self._legacy_snapshots)
        return capture_blender_snapshots(
            self._ctx, self.selected_keys() if selections is None else selections,
            cancel_event=cancel_event,
            progress=lambda index, total, text: self.status_label.setText(f"{text}（{index}/{total}）"),
        )

    def start_export(self, output_path=None, overwrite=None):
        # QPushButton.clicked 会把 checked(bool) 作为第一个位置参数传进来。
        # 直接把它连接到本方法时，False 会落到 output_path 上并让 Path(False)
        # 抛 TypeError；PyQt5 会把槽函数里未捕获的异常升级为 qFatal，表现为闪退。
        if isinstance(output_path, bool):
            output_path = None
        if self.busy or not self.selected_keys():
            self.status_label.setText("空选择或任务进行中，不能开始导出。")
            return False
        blender_path = detect_blender(self.settings, self.path_edit.text().strip())
        if blender_path is None:
            self._detection_valid = False
            self.detection_label.setText("未检测到有效的 Blender；禁止开始导出。")
            self.availabilityChanged.emit()
            return False
        try:
            version = blender_version(blender_path)
        except Exception as exc:
            self._detection_valid = False
            self.detection_label.setText(f"Blender 检测失败，未开始导出：{exc}")
            self.availabilityChanged.emit()
            return False
        self.path_edit.setText(str(blender_path))
        self._detection_valid = True
        self.detection_label.setText(f"已检测到 Blender {version}；后台继续检查 OpenVDB 与体积材质能力。")
        remember_blender_path(self.settings, blender_path)
        if output_path is None:
            default = self._default_output_directory() / f"{self._default_stem()}.blend"
            output_path, _selected = QFileDialog.getSaveFileName(
                self, "导出 Blender 工程", str(default), "Blender 工程 (*.blend)",
            )
            if not output_path:
                return False
        output_path = Path(output_path)
        if output_path.suffix.lower() != ".blend":
            output_path = output_path.with_suffix(output_path.suffix + ".blend" if output_path.suffix else ".blend")
        save_recipe = self.save_recipe_check.isChecked()
        selections = self.selected_keys()
        presets = self.selected_presets()
        volume_mode = self.selected_volume_mode()
        recipe_path = Path(blender_sidecar_path(output_path))
        exists = any(path.exists() for path in (output_path, assets_path_for(output_path), recipe_path))
        if exists and overwrite is None:
            outputs = f"{output_path}\n{assets_path_for(output_path)}\n{recipe_path}"
            removal = ""
            if not save_recipe and recipe_path.exists():
                removal = "\n\n本次未勾选保存复现文件，旧复现配置也会随覆盖移除。"
            answer = QMessageBox.question(
                self, "替换 Blender 工程、资产与复现配置",
                f"目标产物已存在。只有整套新产物完整生成并校验后才会替换：\n{outputs}{removal}\n\n是否继续？",
                QMessageBox.Yes | QMessageBox.Cancel, QMessageBox.Cancel,
            )
            if answer != QMessageBox.Yes:
                return False
        if exists and overwrite is False:
            self.status_label.setText("目标已存在，未开始导出。")
            return False
        log_root = Path.cwd() / ".local" / "logs"
        if getattr(sys, "_MEIPASS", None):
            from PyQt5.QtCore import QStandardPaths
            log_root = Path(QStandardPaths.writableLocation(QStandardPaths.AppLocalDataLocation)) / "logs"
        stamp = datetime.datetime.now().strftime("%Y%m%d-%H%M%S")
        log_path = log_root / f"blender-export-{stamp}-{uuid.uuid4().hex[:8]}.log"
        self._cancel_event = threading.Event()
        self._freezing = True
        self.output_path = None
        self.open_project_button.hide()
        self.open_folder_button.hide()
        self.progress_bar.setValue(0)
        self.status_label.setText("正在逐源逐页冻结精确结果…")
        self._set_busy_widgets(True)
        self.busyChanged.emit(True)
        self.availabilityChanged.emit()
        try:
            snapshots = self._freeze_selected(self._cancel_event, selections)
            self.status_label.setText("正在用首个冻结条目生成参考缩略图…")
            self._update_reference(snapshots)
            request = BlenderProjectRequest(snapshots, presets, volume_mode=volume_mode)
            job = BlenderProjectExportJob(
                request, blender_path, output_path, overwrite=bool(overwrite or exists),
                cancel_event=self._cancel_event, log_path=log_path, save_recipe=save_recipe,
            )
        except Exception as exc:
            self._freezing = False
            self._set_busy_widgets(False)
            self.busyChanged.emit(False)
            self.status_label.setText(f"冻结失败，未开始导出：{exc}")
            self.availabilityChanged.emit()
            notify_context(self._ctx, "error", f"Blender 页面冻结失败：{exc}")
            return False
        task = _BlenderTask(job)
        task.signals.progress.connect(self._on_progress)
        task.signals.succeeded.connect(self._on_succeeded)
        task.signals.failed.connect(self._on_failed)
        self._task = task
        self._freezing = False
        self.status_label.setText("页面与导出设置已冻结；后台转换不受后续窗口变化影响。")
        QThreadPool.globalInstance().start(task)
        return True

    def _set_busy_widgets(self, busy):
        for widget in (
            self.path_edit, self.browse_button, self.detect_button, self.page_tree,
            self.volume_mode_combo, self.save_recipe_check,
            self.index_group_tree, self.new_index_group_button, self.delete_index_group_button,
        ):
            widget.setEnabled(not busy)
        if not busy:
            self._sync_index_group_buttons()
        for check in self.preset_checks.values():
            check.setEnabled(not busy)
        self.cancel_button.setEnabled(busy)

    @pyqtSlot(int, str)
    def _on_progress(self, percent, stage):
        self.progress_bar.setValue(int(percent))
        self.status_label.setText(f"{stage}（{int(percent)}%）")

    @pyqtSlot(object)
    def _on_succeeded(self, result):
        self._task = None
        self._cancel_event = None
        self.output_path = Path(result.blend_path)
        try:
            self.index_store.register_project(
                result.blend_path, group_ids=self.selected_index_group_ids(),
            )
        except OSError:
            pass
        self.progress_bar.setValue(100)
        companion = f" 和 {result.recipe_path.name}" if result.recipe_path is not None else ""
        self.status_label.setText(f"已导出：{result.blend_path}\n移动或分享时请同时携带 {result.assets_path.name}/{companion}。")
        self.open_project_button.show()
        self.open_folder_button.show()
        self._set_busy_widgets(False)
        self.busyChanged.emit(False)
        self.availabilityChanged.emit()
        self.exportSucceeded.emit(str(result.blend_path))

    @pyqtSlot(str, bool)
    def _on_failed(self, message, cancelled):
        self._task = None
        self._freezing = False
        self._cancel_event = None
        self._set_busy_widgets(False)
        self.progress_bar.setValue(0)
        self.status_label.setText("已取消；未修改已有输出。" if cancelled else f"导出失败：{message}")
        self.busyChanged.emit(False)
        self.availabilityChanged.emit()
        if not cancelled:
            notify_context(self._ctx, "error", f"Blender 工程导出失败：{message}")

    def cancel(self):
        if not self.busy or self._cancel_event is None:
            return
        self._cancel_event.set()
        self.cancel_button.setEnabled(False)
        self.status_label.setText("正在取消并清理本次临时产物；已有输出保持不变…")

    def open_project(self):
        if self.output_path is not None:
            QDesktopServices.openUrl(QUrl.fromLocalFile(str(self.output_path)))

    def open_folder(self):
        if self.output_path is not None:
            QDesktopServices.openUrl(QUrl.fromLocalFile(str(self.output_path.parent)))
