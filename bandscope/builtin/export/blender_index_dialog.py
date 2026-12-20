# -*- coding: utf-8 -*-
"""BandScope Blender 工程索引次级窗口：嵌套分组、多归属、批量拖放与悬浮气泡提示。"""
from __future__ import annotations

import json
from pathlib import Path
from typing import Dict, List, Optional, Sequence, Tuple

from PyQt5.QtCore import (
    QEasingCurve, QEvent, QMimeData, QObject, QPoint, QPropertyAnimation,
    QSize, Qt, QTimer, QUrl, pyqtSignal,
)
from PyQt5.QtGui import QBrush, QColor, QDesktopServices, QDrag, QPalette
from PyQt5.QtWidgets import (
    QAbstractItemView, QApplication, QDialog, QFileDialog, QFrame,
    QGraphicsOpacityEffect, QHBoxLayout, QInputDialog, QLabel, QLineEdit,
    QMenu, QMessageBox, QPushButton, QTreeWidget, QTreeWidgetItem,
    QVBoxLayout, QWidget,
)

import bandscope.ui.theme as theme
from bandscope.builtin.export.blender_index import (
    BlenderProjectIndexStore,
    blender_project_exists,
    read_blender_project_marker,
)
from bandscope.ui.fluent_icon import FluentIconLabel

_ITEM_KIND_ROLE = Qt.UserRole + 1
_ITEM_ID_ROLE = Qt.UserRole + 2
_ITEM_SOURCE_GROUP_ROLE = Qt.UserRole + 3
_ITEM_EXISTS_ROLE = Qt.UserRole + 4

_MIME_PROJECTS = "application/x-bandscope-blender-projects"
_MIME_GROUP = "application/x-bandscope-blender-group"

_UNGROUPED_SENTINEL = ""


def _bubble_accent(level: str) -> Tuple[str, str]:
    if level == "warning":
        return theme.WARNING, "⚠"
    if level == "error":
        return theme.DANGER, "✕"
    if level == "success":
        return theme.SUCCESS, "✓"
    return theme.INFO, "ℹ"


class _ThemedBubble(QFrame):
    """适配深/浅色主题的悬浮气泡提示，动态读取 ``bandscope.ui.theme``。"""

    def __init__(self, parent: QWidget, text: str, level: str = "info") -> None:
        super().__init__(parent)
        self._level = level
        self._text = str(text)
        self.setObjectName("blender_index_bubble")
        self.setAttribute(Qt.WA_StyledBackground, True)
        root = QHBoxLayout(self)
        root.setContentsMargins(12, 8, 14, 8)
        root.setSpacing(8)
        self._icon_label = QLabel("", self)
        self._icon_label.setFixedWidth(16)
        self._icon_label.setAlignment(Qt.AlignTop | Qt.AlignHCenter)
        root.addWidget(self._icon_label)
        self._text_label = QLabel(self._text, self)
        self._text_label.setWordWrap(True)
        self._text_label.setMaximumWidth(420)
        root.addWidget(self._text_label, 1)

        self._opacity = QGraphicsOpacityEffect(self)
        self._opacity.setOpacity(0.0)
        self.setGraphicsEffect(self._opacity)
        self._fade = QPropertyAnimation(self._opacity, b"opacity", self)
        self._fade.setDuration(180)
        self._fade.setEasingCurve(QEasingCurve.OutCubic)
        self._timer = QTimer(self)
        self._timer.setSingleShot(True)
        self._timer.timeout.connect(self.dismiss)
        self.apply_theme()
        self._resize_to_text(parent)

    def apply_theme(self) -> None:
        accent, symbol = _bubble_accent(self._level)
        self.setStyleSheet(
            f"#blender_index_bubble {{"
            f"  background-color: {theme.BG_3};"
            f"  border: 1px solid {theme.BORDER_STRONG};"
            f"  border-left: 3px solid {accent};"
            f"  border-radius: {theme.R_M}px;"
            f"}}"
            f"#blender_index_bubble QLabel {{ background: transparent; border: none; }}"
        )
        self._icon_label.setText(symbol)
        self._icon_label.setStyleSheet(f"color: {accent}; font-size: 13px; font-weight: 700;")
        self._text_label.setStyleSheet(f"color: {theme.TEXT_1}; font-size: 12px;")

    def _resize_to_text(self, parent: QWidget) -> None:
        lines = self._text.splitlines() or [""]
        width = max(self._text_label.fontMetrics().horizontalAdvance(line) for line in lines)
        max_w = max(240, min(460, parent.width() - 32))
        self.setFixedWidth(min(max_w, max(240, width + 58)))
        self.adjustSize()

    def show_animated(self, duration_ms: int = 3800) -> None:
        self.show()
        self.raise_()
        self._fade.stop()
        self._fade.setStartValue(0.0)
        self._fade.setEndValue(1.0)
        self._fade.start()
        self._timer.start(max(800, int(duration_ms)))

    def dismiss(self) -> None:
        self._timer.stop()
        self._fade.stop()
        self._fade.setStartValue(self._opacity.opacity())
        self._fade.setEndValue(0.0)
        try:
            self._fade.finished.disconnect()
        except TypeError:
            pass
        self._fade.finished.connect(self._finish)
        self._fade.start()

    def _finish(self) -> None:
        self.close()
        self.deleteLater()

    def dismiss_now(self) -> None:
        self._timer.stop()
        self._fade.stop()
        self.close()
        self.deleteLater()

    def mouseReleaseEvent(self, event) -> None:  # noqa: N802 - Qt API
        if event.button() == Qt.LeftButton:
            self.dismiss()
        super().mouseReleaseEvent(event)


class FloatingBubbleHost(QObject):
    """在指定窗口内显示主题自适应的悬浮气泡框。"""

    def __init__(self, parent: QWidget) -> None:
        super().__init__(parent)
        self._parent = parent
        self._bubbles: List[_ThemedBubble] = []
        parent.installEventFilter(self)

    def show_bubble(self, text: str, level: str = "info", duration_ms: int = 3800) -> _ThemedBubble:
        bubble = _ThemedBubble(self._parent, text, level=level)
        bubble.destroyed.connect(lambda *_args, b=bubble: self._forget(b))
        self._bubbles.append(bubble)
        while len(self._bubbles) > 3:
            old = self._bubbles.pop(0)
            old.dismiss_now()
        bubble.show_animated(duration_ms)
        self._reposition()
        return bubble

    def latest_text(self) -> str:
        return self._bubbles[-1]._text if self._bubbles else ""

    def apply_theme(self) -> None:
        for bubble in list(self._bubbles):
            try:
                bubble.apply_theme()
            except RuntimeError:
                continue

    def clear(self) -> None:
        bubbles = list(self._bubbles)
        self._bubbles.clear()
        for bubble in bubbles:
            try:
                bubble.dismiss_now()
            except RuntimeError:
                continue

    def _forget(self, bubble: _ThemedBubble) -> None:
        try:
            if bubble in self._bubbles:
                self._bubbles.remove(bubble)
            self._reposition()
        except RuntimeError:
            pass

    def _reposition(self) -> None:
        try:
            pw = self._parent.width()
            ph = self._parent.height()
        except RuntimeError:
            return
        y = ph - 62
        for bubble in reversed(self._bubbles):
            try:
                y -= bubble.height()
                x = max(12, (pw - bubble.width()) // 2)
                bubble.move(x, max(12, y))
                bubble.raise_()
                y -= 8
            except RuntimeError:
                continue

    def eventFilter(self, watched, event) -> bool:  # noqa: N802 - Qt API
        if watched is self._parent and event.type() == QEvent.Resize:
            self._reposition()
        return False


class _BlenderIndexTree(QTreeWidget):
    """支持嵌套分组、批量拖放工程（移动/Ctrl 复制多归属）与分组嵌套拖拽。"""

    projectsDropped = pyqtSignal(list, str, bool)  # (items, target_group_id, copy_mode)
    groupDropped = pyqtSignal(str, str)  # (group_id, new_parent_id)
    deleteRequested = pyqtSignal()

    def __init__(self, parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self.setHeaderHidden(True)
        self.setSelectionMode(QAbstractItemView.ExtendedSelection)
        self.setDragEnabled(True)
        self.setAcceptDrops(True)
        self.setDropIndicatorShown(True)
        self.setDragDropMode(QAbstractItemView.DragDrop)
        self.setDefaultDropAction(Qt.MoveAction)
        self.setAnimated(True)
        self.setIndentation(18)
        self.setIconSize(QSize(16, 16))
        self.setContextMenuPolicy(Qt.CustomContextMenu)
        self.setUniformRowHeights(False)

    def _selected_project_payload(self) -> List[List[str]]:
        payload: List[List[str]] = []
        seen = set()
        for item in self.selectedItems():
            if item.data(0, _ITEM_KIND_ROLE) != "project":
                continue
            pid = str(item.data(0, _ITEM_ID_ROLE) or "").strip()
            src = str(item.data(0, _ITEM_SOURCE_GROUP_ROLE) or "").strip()
            key = (pid, src)
            if pid and key not in seen:
                seen.add(key)
                payload.append([pid, src])
        return payload

    def _selected_group_id(self) -> str:
        items = [i for i in self.selectedItems() if i.data(0, _ITEM_KIND_ROLE) == "group"]
        if len(items) != 1:
            return ""
        return str(items[0].data(0, _ITEM_ID_ROLE) or "").strip()

    def startDrag(self, supported_actions) -> None:  # noqa: N802 - Qt API
        projects = self._selected_project_payload()
        if projects:
            mime = QMimeData()
            mime.setData(_MIME_PROJECTS, json.dumps(projects).encode("utf-8"))
            drag = QDrag(self)
            drag.setMimeData(mime)
            drag.exec_(Qt.MoveAction | Qt.CopyAction, Qt.MoveAction)
            return
        group_id = self._selected_group_id()
        if group_id:
            mime = QMimeData()
            mime.setData(_MIME_GROUP, group_id.encode("utf-8"))
            drag = QDrag(self)
            drag.setMimeData(mime)
            drag.exec_(Qt.MoveAction)

    def dragEnterEvent(self, event) -> None:  # noqa: N802 - Qt API
        mime = event.mimeData()
        if mime.hasFormat(_MIME_PROJECTS) or mime.hasFormat(_MIME_GROUP):
            event.acceptProposedAction()
            return
        event.ignore()

    def dragMoveEvent(self, event) -> None:  # noqa: N802 - Qt API
        mime = event.mimeData()
        if mime.hasFormat(_MIME_PROJECTS):
            if event.keyboardModifiers() & Qt.ControlModifier:
                event.setDropAction(Qt.CopyAction)
            else:
                event.setDropAction(Qt.MoveAction)
            event.accept()
            return
        if mime.hasFormat(_MIME_GROUP):
            event.setDropAction(Qt.MoveAction)
            event.accept()
            return
        event.ignore()

    def _target_group_id(self, pos: QPoint) -> str:
        target = self.itemAt(pos)
        if target is None:
            return _UNGROUPED_SENTINEL
        kind = target.data(0, _ITEM_KIND_ROLE)
        if kind == "group":
            return str(target.data(0, _ITEM_ID_ROLE) or "").strip()
        if kind == "ungrouped":
            return _UNGROUPED_SENTINEL
        if kind == "project":
            return str(target.data(0, _ITEM_SOURCE_GROUP_ROLE) or "").strip()
        return _UNGROUPED_SENTINEL

    def dropEvent(self, event) -> None:  # noqa: N802 - Qt API
        mime = event.mimeData()
        target_gid = self._target_group_id(event.pos())
        if mime.hasFormat(_MIME_PROJECTS):
            try:
                raw = json.loads(bytes(mime.data(_MIME_PROJECTS)).decode("utf-8"))
            except (ValueError, UnicodeDecodeError):
                event.ignore()
                return
            items = [
                (str(pair[0]), str(pair[1]))
                for pair in raw
                if isinstance(pair, (list, tuple)) and len(pair) == 2 and str(pair[0]).strip()
            ]
            if not items:
                event.ignore()
                return
            copy_mode = bool(event.keyboardModifiers() & Qt.ControlModifier)
            self.projectsDropped.emit(items, target_gid, copy_mode)
            event.accept()
            return
        if mime.hasFormat(_MIME_GROUP):
            gid = bytes(mime.data(_MIME_GROUP)).decode("utf-8", errors="ignore").strip()
            if gid and gid != target_gid:
                self.groupDropped.emit(gid, target_gid)
                event.accept()
                return
        event.ignore()

    def keyPressEvent(self, event) -> None:  # noqa: N802 - Qt API
        if event.key() in (Qt.Key_Delete, Qt.Key_Backspace):
            if any(i.data(0, _ITEM_KIND_ROLE) == "project" for i in self.selectedItems()):
                self.deleteRequested.emit()
                event.accept()
                return
        super().keyPressEvent(event)


def _format_project_label(record: Dict, exists: bool) -> str:
    name = str(record.get("name") or Path(record.get("blend_path", "")).stem or "未命名工程")
    count = int(record.get("entry_count") or 0)
    exported = str(record.get("exported_at") or "").replace("T", " ")
    if len(exported) > 16:
        exported = exported[:16]
    parts = [name]
    meta = []
    if count:
        meta.append(f"{count} 条目")
    if exported:
        meta.append(exported)
    if meta:
        parts.append(" · ".join(meta))
    if not exists:
        parts.append("[已失效]")
    return "   ".join(parts)


class BlenderProjectIndexDialog(QDialog):
    """BandScope 自有索引浏览器：支持嵌套子分组、多归属、搜索、扫描、批量拖放与右键菜单。"""

    def __init__(
        self,
        store: Optional[BlenderProjectIndexStore] = None,
        *,
        ctx=None,
        parent: Optional[QWidget] = None,
    ) -> None:
        super().__init__(parent)
        self._ctx = ctx
        self.store = store if store is not None else BlenderProjectIndexStore(ctx=ctx)
        self.selected_blend_path: Optional[str] = None
        self._rebuilding = False
        self.setObjectName("blender_project_index_dialog")
        self.setWindowTitle("打开已有 Blender 工程")
        self.resize(780, 580)
        self.setMinimumSize(620, 440)
        self._bubbles = FloatingBubbleHost(self)
        self._build_ui()
        self.apply_theme()
        self.refresh()

    def _build_ui(self) -> None:
        layout = QVBoxLayout(self)
        layout.setContentsMargins(18, 14, 18, 14)
        layout.setSpacing(10)

        header = QHBoxLayout()
        self.title_icon = FluentIconLabel(self, "ic_fluent_folder_open_regular", 18, theme.TEXT_2)
        self.title_icon.setFixedSize(32, 32)
        self.title_icon.setAlignment(Qt.AlignCenter)
        header.addWidget(self.title_icon)
        title_col = QVBoxLayout()
        title_col.setSpacing(2)
        self.title_label = QLabel("打开已有 Blender 工程", self)
        self.title_label.setStyleSheet("font-size: 14px; font-weight: 600;")
        title_col.addWidget(self.title_label)
        self.subtitle_label = QLabel(
            "通过 BandScope 索引管理工程；拖动移动归属，按住 Ctrl 拖动添加到多个分组；删除索引不会删除磁盘文件",
            self,
        )
        self.subtitle_label.setWordWrap(True)
        title_col.addWidget(self.subtitle_label)
        header.addLayout(title_col, 1)
        layout.addLayout(header)

        toolbar = QHBoxLayout()
        toolbar.setSpacing(6)
        self.search_edit = QLineEdit(self)
        self.search_edit.setObjectName("blender_index_search")
        self.search_edit.setPlaceholderText("搜索工程名、路径、来源页或分组…")
        self.search_edit.setClearButtonEnabled(True)
        self.search_edit.textChanged.connect(lambda *_args: self.refresh(reload_store=False))
        toolbar.addWidget(self.search_edit, 1)

        self.new_group_button = QPushButton("新建分组", self)
        self.new_group_button.setObjectName("blender_index_new_group_btn")
        self.new_group_button.clicked.connect(self._on_new_group_clicked)
        toolbar.addWidget(self.new_group_button)

        self.scan_button = QPushButton("扫描文件夹…", self)
        self.scan_button.setObjectName("blender_index_scan_btn")
        self.scan_button.clicked.connect(self.scan_folder)
        toolbar.addWidget(self.scan_button)

        self.refresh_button = QPushButton("刷新", self)
        self.refresh_button.setObjectName("blender_index_refresh_btn")
        self.refresh_button.clicked.connect(lambda: self.refresh(reload_store=True))
        toolbar.addWidget(self.refresh_button)
        for btn in (self.new_group_button, self.scan_button, self.refresh_button):
            theme.style_push_button(btn, "secondary")
        layout.addLayout(toolbar)

        self.tree = _BlenderIndexTree(self)
        self.tree.setObjectName("blender_index_tree")
        self.tree.itemExpanded.connect(self._on_item_expanded)
        self.tree.itemCollapsed.connect(self._on_item_collapsed)
        self.tree.itemSelectionChanged.connect(self._sync_buttons)
        self.tree.itemDoubleClicked.connect(self._on_item_double_clicked)
        self.tree.customContextMenuRequested.connect(self._on_context_menu)
        self.tree.projectsDropped.connect(self._on_projects_dropped)
        self.tree.groupDropped.connect(self._on_group_dropped)
        self.tree.deleteRequested.connect(self._remove_selected_from_index)
        layout.addWidget(self.tree, 1)

        self.summary_label = QLabel("", self)
        self.summary_label.setWordWrap(True)
        layout.addWidget(self.summary_label)

        footer = QHBoxLayout()
        self.browse_button = QPushButton("浏览本地文件…", self)
        self.browse_button.setObjectName("blender_index_browse_btn")
        self.browse_button.clicked.connect(self.browse_local_file)
        theme.style_push_button(self.browse_button, "secondary")
        footer.addWidget(self.browse_button)
        footer.addStretch(1)

        self.open_button = QPushButton("打开工程", self)
        self.open_button.setObjectName("blender_index_open_btn")
        self.open_button.clicked.connect(self.accept_selected)
        theme.style_push_button(self.open_button, "primary")
        footer.addWidget(self.open_button)

        self.close_button = QPushButton("关闭", self)
        self.close_button.setObjectName("blender_index_close_btn")
        self.close_button.clicked.connect(self.reject)
        theme.style_push_button(self.close_button, "secondary")
        footer.addWidget(self.close_button)
        layout.addLayout(footer)

    def apply_theme(self) -> None:
        self.title_icon.setStyleSheet(
            f"background: {theme.BG_3}; border: 1px solid {theme.BORDER_HEX}; border-radius: 7px;"
        )
        self.title_label.setStyleSheet(f"color: {theme.TEXT_1}; font-size: 14px; font-weight: 600;")
        self.subtitle_label.setStyleSheet(f"color: {theme.TEXT_3}; font-size: 11px;")
        self.summary_label.setStyleSheet(f"color: {theme.TEXT_2}; font-size: 11px;")
        self.tree.setStyleSheet(
            f"#blender_index_tree {{"
            f"  background-color: {theme.BG_1};"
            f"  border: 1px solid {theme.BORDER_HEX};"
            f"  border-radius: {theme.R_M}px;"
            f"  color: {theme.TEXT_1};"
            f"  padding: 4px;"
            f"}}"
            f"#blender_index_tree::item {{"
            f"  padding: 5px 6px;"
            f"  border-radius: {theme.R_S}px;"
            f"}}"
            f"#blender_index_tree::item:hover {{"
            f"  background-color: {theme.ACCENT_SOFT};"
            f"}}"
            f"#blender_index_tree::item:selected {{"
            f"  background-color: {theme.BG_4};"
            f"  color: {theme.TEXT_1};"
            f"}}"
        )
        self.search_edit.setStyleSheet(
            f"QLineEdit#blender_index_search {{"
            f"  background-color: {theme.BG_1};"
            f"  border: 1px solid {theme.BORDER_HEX};"
            f"  border-radius: {theme.R_S}px;"
            f"  color: {theme.TEXT_1};"
            f"  padding: 5px 8px;"
            f"}}"
            f"QLineEdit#blender_index_search:focus {{"
            f"  border-color: {theme.BORDER_STRONG};"
            f"}}"
        )
        for btn in (
            self.new_group_button,
            self.scan_button,
            self.refresh_button,
            self.browse_button,
            self.close_button,
        ):
            theme.style_push_button(btn, "secondary")
        theme.style_push_button(self.open_button, "primary")
        self._bubbles.apply_theme()
        if hasattr(self, "tree"):
            self._restyle_tree_items()

    def _restyle_tree_items(self) -> None:
        folder_icon = theme.fluent_icon("ic_fluent_folder_regular", 16, theme.TEXT_2)
        cube_ok = theme.fluent_icon("ic_fluent_cube_regular", 16, theme.TEXT_1)
        cube_missing = theme.fluent_icon("ic_fluent_cube_regular", 16, theme.TEXT_3)
        stack = [self.tree.topLevelItem(i) for i in range(self.tree.topLevelItemCount())]
        while stack:
            item = stack.pop()
            if item is None:
                continue
            kind = item.data(0, _ITEM_KIND_ROLE)
            if kind in ("group", "ungrouped"):
                item.setIcon(0, folder_icon)
                item.setForeground(0, QBrush(QColor(theme.TEXT_1 if kind == "group" else theme.TEXT_2)))
            elif kind == "project":
                exists = bool(item.data(0, _ITEM_EXISTS_ROLE))
                item.setIcon(0, cube_ok if exists else cube_missing)
                item.setForeground(0, QBrush(QColor(theme.TEXT_1 if exists else theme.TEXT_3)))
            for idx in range(item.childCount()):
                stack.append(item.child(idx))

    def _matches_query(self, record: Dict, query: str) -> bool:
        if not query:
            return True
        hay = [
            str(record.get("name") or ""),
            str(record.get("blend_path") or ""),
            str(record.get("project_id") or ""),
            *(str(t) for t in record.get("entry_titles") or ()),
            *(self.store.group_path(gid) for gid in record.get("group_ids") or ()),
        ]
        joined = "\n".join(hay).lower()
        return query in joined

    def _make_project_item(self, record: Dict, source_group_id: str) -> QTreeWidgetItem:
        exists = blender_project_exists(record)
        label = _format_project_label(record, exists)
        item = QTreeWidgetItem([label])
        item.setData(0, _ITEM_KIND_ROLE, "project")
        item.setData(0, _ITEM_ID_ROLE, record["project_id"])
        item.setData(0, _ITEM_SOURCE_GROUP_ROLE, source_group_id)
        item.setData(0, _ITEM_EXISTS_ROLE, exists)
        group_names = [self.store.group_path(gid) for gid in record.get("group_ids") or ()]
        titles = record.get("entry_titles") or []
        tip_lines = [
            f"工程：{record.get('name', '')}",
            f"路径：{record.get('blend_path', '')}",
            f"状态：{'正常' if exists else '已失效（.blend 或 .assets/scene.json 不存在）'}",
            f"ID：{record.get('project_id', '')}",
            f"分组：{', '.join(group_names) if group_names else '根目录（未分组）'}",
        ]
        if titles:
            tip_lines.append(f"条目：{', '.join(titles[:8])}")
        if record.get("exported_at"):
            tip_lines.append(f"导出时间：{record['exported_at']}")
        item.setToolTip(0, "\n".join(tip_lines))
        return item

    def refresh(self, *, reload_store: bool = True) -> None:
        if reload_store:
            self.store.reload()
        query = self.search_edit.text().strip().lower()
        self._rebuilding = True
        try:
            self.tree.clear()
            all_projects = self.store.projects()
            all_groups = self.store.groups()
            missing_count = sum(1 for rec in all_projects if not blender_project_exists(rec))

            def populate_group(parent_widget, parent_gid: str) -> bool:
                any_visible = False
                for group in self.store.child_groups(parent_gid):
                    gid = group["id"]
                    group_item = QTreeWidgetItem([group["name"]])
                    group_item.setData(0, _ITEM_KIND_ROLE, "group")
                    group_item.setData(0, _ITEM_ID_ROLE, gid)
                    group_item.setData(0, _ITEM_SOURCE_GROUP_ROLE, parent_gid)
                    if parent_widget is self.tree:
                        self.tree.addTopLevelItem(group_item)
                    else:
                        parent_widget.addChild(group_item)
                    has_child_group = populate_group(group_item, gid)
                    group_matches = bool(query) and query in group["name"].lower()
                    direct_projects = self.store.projects_in_group(gid)
                    shown_projects = 0
                    for rec in direct_projects:
                        if group_matches or self._matches_query(rec, query):
                            group_item.addChild(self._make_project_item(rec, gid))
                            shown_projects += 1
                    total_in_group = len(direct_projects)
                    group_item.setText(0, f"{group['name']}  ({total_in_group})")
                    if query and not (has_child_group or shown_projects or group_matches):
                        parent_widget_remove = (
                            self.tree.takeTopLevelItem(self.tree.indexOfTopLevelItem(group_item))
                            if parent_widget is self.tree
                            else parent_widget.removeChild(group_item)
                        )
                        del parent_widget_remove
                        continue
                    group_item.setExpanded(True if query else self.store.is_expanded(gid, default=True))
                    any_visible = True
                return any_visible

            populate_group(self.tree, "")

            ungrouped = self.store.projects_in_group("")
            matched_ungrouped = [rec for rec in ungrouped if self._matches_query(rec, query)]
            if matched_ungrouped or (not query and ungrouped):
                root_bucket = QTreeWidgetItem([f"未分组  ({len(ungrouped)})"])
                root_bucket.setData(0, _ITEM_KIND_ROLE, "ungrouped")
                root_bucket.setData(0, _ITEM_ID_ROLE, _UNGROUPED_SENTINEL)
                root_bucket.setData(0, _ITEM_SOURCE_GROUP_ROLE, _UNGROUPED_SENTINEL)
                root_bucket.setFlags(root_bucket.flags() & ~Qt.ItemIsDragEnabled)
                self.tree.addTopLevelItem(root_bucket)
                for rec in matched_ungrouped:
                    root_bucket.addChild(self._make_project_item(rec, _UNGROUPED_SENTINEL))
                root_bucket.setExpanded(True)
            self._restyle_tree_items()
        finally:
            self._rebuilding = False

        if not all_projects and not all_groups:
            self.summary_label.setText("暂无已索引工程；导出时自动登记，也可点击「扫描文件夹…」或「浏览本地文件…」。")
        else:
            extra = f" · 已失效 {missing_count} 个（已灰显）" if missing_count else ""
            self.summary_label.setText(
                f"共 {len(all_projects)} 个工程 · {len(all_groups)} 个分组{extra}。"
                "提示：删除索引条目或分组不会删除磁盘上的 Blender 工程。"
            )
        self._sync_buttons()

    def _on_item_expanded(self, item: QTreeWidgetItem) -> None:
        if self._rebuilding:
            return
        if item.data(0, _ITEM_KIND_ROLE) == "group":
            self.store.set_expanded(str(item.data(0, _ITEM_ID_ROLE) or ""), True)

    def _on_item_collapsed(self, item: QTreeWidgetItem) -> None:
        if self._rebuilding:
            return
        if item.data(0, _ITEM_KIND_ROLE) == "group":
            self.store.set_expanded(str(item.data(0, _ITEM_ID_ROLE) or ""), False)

    def _selected_project_entries(self) -> List[Tuple[str, str]]:
        result: List[Tuple[str, str]] = []
        seen = set()
        for item in self.tree.selectedItems():
            if item.data(0, _ITEM_KIND_ROLE) != "project":
                continue
            pid = str(item.data(0, _ITEM_ID_ROLE) or "").strip()
            src = str(item.data(0, _ITEM_SOURCE_GROUP_ROLE) or "").strip()
            if pid and (pid, src) not in seen:
                seen.add((pid, src))
                result.append((pid, src))
        return result

    def _selected_unique_project_ids(self) -> List[str]:
        seen = set()
        result: List[str] = []
        for pid, _src in self._selected_project_entries():
            if pid not in seen:
                seen.add(pid)
                result.append(pid)
        return result

    def _single_selected_group_id(self) -> str:
        items = [i for i in self.tree.selectedItems() if i.data(0, _ITEM_KIND_ROLE) == "group"]
        if len(items) == 1:
            return str(items[0].data(0, _ITEM_ID_ROLE) or "").strip()
        return ""

    def _sync_buttons(self) -> None:
        pids = self._selected_unique_project_ids()
        can_open = False
        if len(pids) == 1:
            rec = self.store.get_project(pids[0])
            can_open = bool(rec and blender_project_exists(rec))
        self.open_button.setEnabled(can_open)

    def _prompt_group_name(self, title: str, label: str, default: str = "") -> str:
        text, ok = QInputDialog.getText(self, title, label, text=default)
        return text.strip() if ok else ""

    def _on_new_group_clicked(self) -> None:
        parent_id = self._single_selected_group_id()
        title = "新建子分组" if parent_id else "新建分组"
        hint = (
            f"在「{self.store.group_path(parent_id)}」下创建子分组："
            if parent_id else "输入新分组名称："
        )
        name = self._prompt_group_name(title, hint)
        if not name:
            return
        group = self.store.create_group(name, parent_id=parent_id)
        if group is None:
            self._bubbles.show_bubble("分组创建失败（名称为空、父分组无效或已达上限）。", "warning")
            return
        self.refresh(reload_store=False)
        self._bubbles.show_bubble(f"已创建分组「{self.store.group_path(group['id'])}」。", "success", 2800)

    def _create_group_and_return_id(self, parent_id: str = "") -> str:
        name = self._prompt_group_name(
            "新建子分组" if parent_id else "新建分组",
            "输入分组名称：",
        )
        if not name:
            return ""
        group = self.store.create_group(name, parent_id=parent_id)
        return group["id"] if group else ""

    def _rename_group(self, group_id: str) -> None:
        group = self.store.get_group(group_id)
        if group is None:
            return
        name = self._prompt_group_name("重命名分组", "输入新的分组名称：", default=group["name"])
        if not name:
            return
        self.store.rename_group(group_id, name)
        self.refresh(reload_store=False)
        self._bubbles.show_bubble(f"分组已重命名为「{name}」。", "info", 2600)

    def _delete_group(self, group_id: str) -> None:
        group = self.store.get_group(group_id)
        if group is None:
            return
        answer = QMessageBox.question(
            self,
            "删除分组",
            f"确定删除分组「{self.store.group_path(group_id)}」吗？\n\n"
            "其内部子分组将释放至根目录，内部工程将移除该分组归属"
            "（若不再属于其他分组则出现在根目录「未分组」）。\n"
            "磁盘上的 Blender 工程文件不会被删除。",
            QMessageBox.Yes | QMessageBox.Cancel,
            QMessageBox.Cancel,
        )
        if answer != QMessageBox.Yes:
            return
        result = self.store.delete_group(group_id)
        if not result.deleted:
            return
        self.refresh(reload_store=False)
        self._bubbles.show_bubble(
            f"已删除分组「{group['name']}」：释放 {result.released_subgroups} 个子分组、"
            f"{result.detached_projects} 条归属（{result.orphaned_projects} 个回到未分组）。"
            "磁盘上的 Blender 工程未删除。",
            "info",
            4500,
        )

    def _on_projects_dropped(self, items: list, target_group_id: str, copy_mode: bool) -> None:
        pairs = [(str(pid), str(src)) for pid, src in items]
        if copy_mode:
            if not target_group_id:
                self._bubbles.show_bubble("按住 Ctrl 拖放需指定目标分组以添加多归属。", "warning", 3000)
                return
            changed = self.store.add_projects_to_group([pid for pid, _ in pairs], target_group_id)
            target_label = self.store.group_path(target_group_id)
            self.refresh(reload_store=False)
            self._bubbles.show_bubble(
                f"已将 {changed} 个工程添加到「{target_label}」（保留原分组归属）。",
                "success",
                3200,
            )
            return
        changed = self.store.move_projects_to_group(pairs, target_group_id)
        self.refresh(reload_store=False)
        if changed:
            dest = f"「{self.store.group_path(target_group_id)}」" if target_group_id else "根目录（未分组）"
            self._bubbles.show_bubble(f"已移动 {changed} 个工程至 {dest}。", "success", 2800)

    def _on_group_dropped(self, group_id: str, new_parent_id: str) -> None:
        if not self.store.move_group(group_id, new_parent_id):
            self._bubbles.show_bubble("不能将分组移动到自身或其子分组中。", "warning", 3200)
            return
        self.refresh(reload_store=False)
        dest = f"「{self.store.group_path(new_parent_id)}」" if new_parent_id else "根目录"
        self._bubbles.show_bubble(f"分组已移动至 {dest}。", "info", 2800)

    def _remove_selected_from_index(self) -> None:
        pids = self._selected_unique_project_ids()
        if not pids:
            return
        removed = self.store.remove_projects(pids)
        self.refresh(reload_store=False)
        if removed:
            self._bubbles.show_bubble(
                f"已从索引移除 {removed} 个工程（磁盘上的 Blender 工程文件未被删除）。",
                "warning",
                4500,
            )

    def _populate_group_submenu(self, menu: QMenu, callback, *, include_root: bool = False) -> None:
        if include_root:
            act_root = menu.addAction("根目录（未分组）")
            act_root.triggered.connect(lambda: callback(_UNGROUPED_SENTINEL))
            menu.addSeparator()
        tree_groups = self.store.iter_groups_tree()
        for group, depth in tree_groups:
            indent = "　" * depth
            action = menu.addAction(f"{indent}{group['name']}")
            gid = group["id"]
            action.triggered.connect(lambda _checked=False, target=gid: callback(target))
        if tree_groups:
            menu.addSeparator()
        act_new = menu.addAction("新建分组并执行…")
        act_new.triggered.connect(lambda: self._new_group_then(callback))

    def _new_group_then(self, callback) -> None:
        gid = self._create_group_and_return_id("")
        if gid:
            callback(gid)

    def _on_context_menu(self, pos: QPoint) -> None:
        clicked = self.tree.itemAt(pos)
        menu = QMenu(self)
        if clicked is None:
            act_new = menu.addAction("新建根分组…")
            act_new.triggered.connect(lambda: self._new_root_group())
            act_scan = menu.addAction("扫描文件夹…")
            act_scan.triggered.connect(self.scan_folder)
            act_refresh = menu.addAction("刷新状态")
            act_refresh.triggered.connect(lambda: self.refresh(reload_store=True))
            menu.exec_(self.tree.viewport().mapToGlobal(pos))
            return

        if not clicked.isSelected():
            self.tree.clearSelection()
            clicked.setSelected(True)

        kind = clicked.data(0, _ITEM_KIND_ROLE)
        if kind == "group":
            gid = str(clicked.data(0, _ITEM_ID_ROLE) or "").strip()
            act_sub = menu.addAction("新建子分组…")
            act_sub.triggered.connect(lambda: self._new_child_group(gid))
            act_rename = menu.addAction("重命名分组…")
            act_rename.triggered.connect(lambda: self._rename_group(gid))
            menu.addSeparator()
            act_del = menu.addAction("删除分组…")
            act_del.triggered.connect(lambda: self._delete_group(gid))
            menu.exec_(self.tree.viewport().mapToGlobal(pos))
            return

        if kind == "ungrouped":
            act_new = menu.addAction("新建根分组…")
            act_new.triggered.connect(self._new_root_group)
            act_scan = menu.addAction("扫描文件夹…")
            act_scan.triggered.connect(self.scan_folder)
            menu.exec_(self.tree.viewport().mapToGlobal(pos))
            return

        entries = self._selected_project_entries()
        pids = self._selected_unique_project_ids()
        if not pids:
            return
        batch_prefix = "批量" if len(pids) > 1 else ""
        if len(pids) == 1:
            rec = self.store.get_project(pids[0])
            exists = bool(rec and blender_project_exists(rec))
            act_edit = menu.addAction("在 BandScope 中打开编辑")
            act_edit.setEnabled(exists)
            act_edit.triggered.connect(self.accept_selected)
            act_blender = menu.addAction("用 Blender 直接打开")
            act_blender.setEnabled(exists)
            act_blender.triggered.connect(lambda: self._open_with_system(rec["blend_path"]))
            act_folder = menu.addAction("打开所在文件夹")
            act_folder.setEnabled(exists)
            act_folder.triggered.connect(lambda: self._open_with_system(str(Path(rec["blend_path"]).parent)))
            menu.addSeparator()

        add_menu = menu.addMenu(f"{batch_prefix}添加到分组")
        self._populate_group_submenu(
            add_menu,
            lambda target: self._batch_add_to_group(pids, target),
            include_root=False,
        )
        move_menu = menu.addMenu(f"{batch_prefix}移动到分组")
        self._populate_group_submenu(
            move_menu,
            lambda target: self._batch_move_to_group(entries, target),
            include_root=True,
        )
        source_groups = {src for _pid, src in entries if src}
        if len(source_groups) == 1:
            src_gid = next(iter(source_groups))
            src_group = self.store.get_group(src_gid)
            if src_group is not None:
                act_detach = menu.addAction(f"从分组「{src_group['name']}」移除")
                act_detach.triggered.connect(lambda: self._batch_detach_from_group(pids, src_gid))

        menu.addSeparator()
        if len(pids) == 1:
            act_relocate = menu.addAction("重新定位…")
            act_relocate.triggered.connect(lambda: self._relocate_project(pids[0]))
        act_remove = menu.addAction(f"{batch_prefix}从索引移除（不删磁盘文件）")
        act_remove.triggered.connect(self._remove_selected_from_index)
        menu.exec_(self.tree.viewport().mapToGlobal(pos))

    def _new_root_group(self) -> None:
        gid = self._create_group_and_return_id("")
        if gid:
            self.refresh(reload_store=False)
            self._bubbles.show_bubble(f"已创建分组「{self.store.group_path(gid)}」。", "success", 2800)

    def _new_child_group(self, parent_id: str) -> None:
        gid = self._create_group_and_return_id(parent_id)
        if gid:
            self.refresh(reload_store=False)
            self._bubbles.show_bubble(f"已创建子分组「{self.store.group_path(gid)}」。", "success", 2800)

    def _batch_add_to_group(self, project_ids: Sequence[str], target_gid: str) -> None:
        changed = self.store.add_projects_to_group(project_ids, target_gid)
        self.refresh(reload_store=False)
        self._bubbles.show_bubble(
            f"已将 {changed} 个工程添加到「{self.store.group_path(target_gid)}」。",
            "success",
            3000,
        )

    def _batch_move_to_group(self, entries: Sequence[Tuple[str, str]], target_gid: str) -> None:
        changed = self.store.move_projects_to_group(entries, target_gid)
        self.refresh(reload_store=False)
        dest = f"「{self.store.group_path(target_gid)}」" if target_gid else "根目录（未分组）"
        self._bubbles.show_bubble(f"已将 {changed} 个工程移动至 {dest}。", "success", 3000)

    def _batch_detach_from_group(self, project_ids: Sequence[str], group_id: str) -> None:
        changed = self.store.remove_projects_from_group(project_ids, group_id)
        self.refresh(reload_store=False)
        self._bubbles.show_bubble(
            f"已将 {changed} 个工程从当前分组移除（若无其他分组归属将显示在根目录）。",
            "info",
            3400,
        )

    def _relocate_project(self, project_id: str) -> None:
        blend_path, _ = QFileDialog.getOpenFileName(
            self, "重新定位 BandScope Blender 工程", str(Path.home()), "Blender 工程 (*.blend)",
        )
        if not blend_path:
            return
        updated = self.store.relocate_project(project_id, blend_path)
        if updated is None:
            self._bubbles.show_bubble("所选工程不含有效的 BandScope 标记（project_id），无法重新定位。", "warning", 4000)
            return
        self.refresh(reload_store=False)
        self._bubbles.show_bubble(f"已更新工程路径：{updated['blend_path']}", "success", 3200)

    @staticmethod
    def _open_with_system(path: str) -> None:
        QDesktopServices.openUrl(QUrl.fromLocalFile(str(path)))

    def scan_folder(self, directory: Optional[str] = None) -> None:
        if directory is None:
            directory = QFileDialog.getExistingDirectory(
                self, "选择要扫描的文件夹", str(Path.home()),
            )
        if not directory:
            return
        result = self.store.scan_directory(directory)
        self.refresh(reload_store=False)
        self._bubbles.show_bubble(
            f"扫描完成：新增 {result.added} 个、更新 {result.updated} 个、跳过 {result.skipped} 个（无标记或缺少 .blend）。",
            "success" if (result.added or result.updated) else "info",
            4200,
        )

    def browse_local_file(self) -> None:
        blend_path, _ = QFileDialog.getOpenFileName(
            self, "打开 BandScope Blender 工程", str(Path.home()), "Blender 工程 (*.blend)",
        )
        if not blend_path:
            return
        marker = read_blender_project_marker(blend_path)
        if marker is not None:
            self.store.register_project(blend_path)
        self.selected_blend_path = str(blend_path)
        self.accept()

    def _on_item_double_clicked(self, item: QTreeWidgetItem, _col: int) -> None:
        if item.data(0, _ITEM_KIND_ROLE) == "project":
            self.accept_selected()

    def accept_selected(self) -> None:
        pids = self._selected_unique_project_ids()
        if len(pids) != 1:
            return
        rec = self.store.get_project(pids[0])
        if rec is None:
            return
        if not blender_project_exists(rec):
            self._bubbles.show_bubble(
                "该工程文件已失效，请右键选择「重新定位…」或「从索引移除」。",
                "warning",
                4000,
            )
            return
        self.store.mark_opened(pids[0])
        self.selected_blend_path = str(rec["blend_path"])
        self.accept()

    def closeEvent(self, event) -> None:  # noqa: N802 - Qt API
        self._bubbles.clear()
        super().closeEvent(event)

    def reject(self) -> None:
        self._bubbles.clear()
        super().reject()


__all__ = [
    "BlenderProjectIndexDialog",
    "FloatingBubbleHost",
]
