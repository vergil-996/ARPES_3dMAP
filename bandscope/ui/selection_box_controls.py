"""框选工具的浮窗、数据模型与控制器。

与裁剪工具完全独立：每个结果页有自己的编号池（从 1 起分配 Z1、Z2……，删除后空出的
最小正整数由下一次新建复填），每个盒框可以在浮窗里改名，「移除选区」只在这里出现。
"""
from dataclasses import dataclass, replace
from typing import Any

from PyQt5.QtCore import QObject, Qt, pyqtSignal
from PyQt5.QtGui import QCursor
from PyQt5.QtWidgets import QHBoxLayout, QLabel, QLineEdit, QPushButton

import bandscope.ui.theme as theme
from bandscope.core.crop_model import reorient_volume_selection, selection_for_context
from bandscope.ui.crop_controls import FloatingBoundsPopup


_USE_CACHED_E_FLIP = object()
#: 区域名称的最大长度：标号要画在画布上，太长会盖住数据。
NAME_MAX_LENGTH = 40


@dataclass(frozen=True)
class SelectionBoxEntry:
    """一个框选盒框：编号、自定义名称（空串表示未改名）与几何。"""

    selection_id: int
    name: str
    selection: Any

    @property
    def label(self) -> str:
        """画布标号与弹窗标题用：自定义名称优先，未改名时是 Z{编号}。"""
        return self.name or f"Z{self.selection_id}"


class SelectionBoxPopup(FloatingBoundsPopup):
    """框选盒框的交互浮窗：区域名称读写框、坐标输入与独有的「移除选区」。"""

    remove_requested = pyqtSignal()
    #: 用户正在输入区域名称（逐字发出，画布标号与标题实时跟着变）。
    name_edited = pyqtSignal(str)

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setObjectName("selection_box_popup")
        self.set_title("框选范围")
        self.remove_button = QPushButton("移除选区", self)
        self.remove_button.setFixedHeight(34)
        theme.style_push_button(self.remove_button, "danger")
        self.remove_button.clicked.connect(self.remove_requested)
        self.actions_layout.addWidget(self.remove_button, 1)
        self.set_entry(None)

    def _add_extra_rows(self, layout):
        row = QHBoxLayout()
        row.setSpacing(8)
        name_label = QLabel("区域名称", self)
        name_label.setStyleSheet(theme.field_label_qss())
        self.name_edit = QLineEdit(self)
        self.name_edit.setFixedHeight(32)
        self.name_edit.setStyleSheet(theme.value_input_qss())
        self.name_edit.setCursor(Qt.IBeamCursor)
        self.name_edit.setClearButtonEnabled(True)
        self.name_edit.setMaxLength(NAME_MAX_LENGTH)
        name_label.setBuddy(self.name_edit)
        self.name_edit.textEdited.connect(self.name_edited)
        row.addWidget(name_label)
        row.addWidget(self.name_edit, 1)
        layout.addLayout(row)

    def set_entry(self, entry):
        """按盒框刷新标题、名称框与坐标；entry 为 None 时全部置灰。"""
        self.set_bounds(entry.selection if entry is not None else None)
        label = entry.label if entry is not None else ""
        self.set_title(f"框选范围 {label}" if label else "框选范围")
        self.name_edit.setPlaceholderText(
            f"Z{entry.selection_id}" if entry is not None else "Z—"
        )
        name = entry.name if entry is not None else ""
        if self.name_edit.text() != name:
            self.name_edit.setText(name)
        self.name_edit.setEnabled(entry is not None)
        self.remove_button.setEnabled(entry is not None)


class SelectionBoxController(QObject):
    """框选工具：每页独立编号池、可改名的多个盒框。

    selection_changed 只在活动盒框的几何 / 归属变化时发出；增删盒框与改名另发
    entries_changed，宿主据此重画标号。
    """

    selection_changed = pyqtSignal()
    entries_changed = pyqtSignal()

    def __init__(self, parent=None):
        super().__init__(parent)
        self.popup = SelectionBoxPopup(parent)
        self.cursor = QCursor(Qt.CrossCursor)
        self.enabled = False
        self.page_id = None
        self.selection = None
        self._entries = {}
        self._active_ids = {}
        self._context = None
        self._e_flip = False
        self._syncing = False
        self.popup.edited.connect(self.commit_edits)
        self.popup.remove_requested.connect(self._remove_active)
        self.popup.name_edited.connect(self._on_name_edited)

    # ------------------------------------------------------------------ 读取
    def _page_entries(self, page_id=None):
        page_id = self.page_id if page_id is None else page_id
        return self._entries.get(page_id) or {}

    @property
    def active_selection_id(self):
        selection_id = self._active_ids.get(self.page_id)
        if selection_id not in self._page_entries():
            return None
        return selection_id

    def entries_for_page(self, page_id=None):
        return tuple(self._page_entries(page_id).values())

    def selections_for_page(self, page_id=None):
        """(编号, 选区) 对：与旧裁剪控制器的读取口径一致，下游消费方直接用。"""
        return tuple(
            (entry.selection_id, entry.selection) for entry in self.entries_for_page(page_id)
        )

    def entry(self, selection_id, page_id=None):
        return self._page_entries(page_id).get(selection_id)

    def selection_label(self, selection_id):
        entry = self.entry(selection_id)
        if entry is not None:
            return entry.label
        return f"Z{selection_id}" if selection_id is not None else ""

    def selection_name(self, selection_id):
        entry = self.entry(selection_id)
        return entry.name if entry is not None else ""

    def _active_entry(self):
        return self.entry(self.active_selection_id)

    # ------------------------------------------------------------------ 内部
    def _next_selection_id(self, page_id):
        """这一页编号池里最小的空闲正整数：删除后空出的编号由下一次新建复填。"""
        used = self._page_entries(page_id)
        selection_id = 1
        while selection_id in used:
            selection_id += 1
        return selection_id

    def _default_selection(self, context, e_flip, existing_count):
        default = selection_for_context(context, e_flip=e_flip)
        if default is None:
            return None
        fraction = 0
        if default.view == "2d":
            fraction = .1 if not existing_count else .4 - .2 / (2 ** (existing_count - 1))
        elif existing_count:
            fraction = .4 - .3 / (2 ** (existing_count - 1))
        if fraction:
            bounds = []
            for low, high in zip(default.bounds[::2], default.bounds[1::2]):
                inset = (high - low) * fraction
                bounds.extend((low + inset, high - inset))
            default = replace(default, bounds=tuple(bounds))
        return default

    def _sync_popup(self):
        self._syncing = True
        try:
            self.popup.set_entry(self._active_entry())
        finally:
            self._syncing = False

    def _set_active_entry(self, selection_id, *, notify=True):
        if self.page_id is not None:
            if selection_id is None:
                self._active_ids.pop(self.page_id, None)
            else:
                self._active_ids[self.page_id] = selection_id
        entry = self.entry(selection_id)
        self.selection = entry.selection if entry is not None else None
        self._sync_popup()
        if notify:
            self.selection_changed.emit()

    # ------------------------------------------------------------------ 页面与盒框
    def activate(self, page_id, context, *, e_flip=False):
        """切到这一页：恢复它已有的盒框；没有就留空（工具开启时再新建）。"""
        if self.page_id != page_id:
            self.popup.hide()
        self.page_id = page_id
        if context is not None:
            self._context = context
        self._e_flip = e_flip
        entries = self._entries.setdefault(page_id, {}) if page_id is not None else {}
        default = selection_for_context(context, e_flip=e_flip) if context is not None else None
        if default is not None and entries:
            # 页面换了视图 / 坐标轴：旧盒框不再适用，整页清掉。
            stale = any(
                (entry.selection.view, entry.selection.axes) != (default.view, default.axes)
                for entry in entries.values()
            )
            if stale:
                entries.clear()
                self._active_ids.pop(page_id, None)
        selection_id = self._active_ids.get(page_id)
        if selection_id not in entries:
            selection_id = next(iter(entries), None)
        entry = entries.get(selection_id)
        if entry is not None and default is not None:
            entry = replace(entry, selection=reorient_volume_selection(context, entry.selection, e_flip))
            entries[selection_id] = entry
        self._set_active_entry(selection_id, notify=False)

    def add_selection(self, context=None, *, e_flip=_USE_CACHED_E_FLIP):
        if context is None:
            context = self._context
            if e_flip is _USE_CACHED_E_FLIP:
                e_flip = self._e_flip
        elif e_flip is _USE_CACHED_E_FLIP:
            e_flip = False
        if self.page_id is None or context is None:
            return None
        entries = self._entries.setdefault(self.page_id, {})
        selection = self._default_selection(context, e_flip, len(entries))
        if selection is None:
            return None
        selection_id = self._next_selection_id(self.page_id)
        entries[selection_id] = SelectionBoxEntry(selection_id, "", selection)
        self._set_active_entry(selection_id, notify=False)
        self.selection_changed.emit()
        self.entries_changed.emit()
        return selection_id

    def activate_selection(self, selection_id, *, notify=True):
        if selection_id not in self._page_entries():
            return False
        self._set_active_entry(selection_id, notify=notify)
        return True

    def update_selection(self, selection_id, selection, *, notify=True):
        entries = self._page_entries()
        entry = entries.get(selection_id)
        if entry is None:
            return False
        entries[selection_id] = replace(entry, selection=selection)
        if selection_id == self.active_selection_id:
            self._set_active_entry(selection_id, notify=notify)
        elif notify:
            self.selection_changed.emit()
        return True

    def remove_selection(self, selection_id):
        entries = self._page_entries()
        if selection_id not in entries:
            return False
        selection_ids = list(entries)
        removed_index = selection_ids.index(selection_id)
        was_active = selection_id == self.active_selection_id
        del entries[selection_id]
        if was_active:
            next_id = None
            if removed_index < len(selection_ids) - 1:
                next_id = selection_ids[removed_index + 1]
            elif removed_index:
                next_id = selection_ids[removed_index - 1]
            self._set_active_entry(next_id, notify=False)
        self.selection_changed.emit()
        self.entries_changed.emit()
        return True

    def _remove_active(self):
        if self.remove_selection(self.active_selection_id):
            self.popup.hide()

    def set_name(self, selection_id, name):
        """改区域名称；空串表示恢复默认的 Z{编号}。"""
        entries = self._page_entries()
        entry = entries.get(selection_id)
        if entry is None:
            return False
        name = str(name).strip()
        if entry.name == name:
            return False
        entries[selection_id] = replace(entry, name=name)
        if selection_id == self.active_selection_id:
            self._syncing = True
            try:
                self.popup.set_entry(entries[selection_id])
            finally:
                self._syncing = False
        self.entries_changed.emit()
        return True

    def _on_name_edited(self, text):
        if self._syncing:
            return
        self.set_name(self.active_selection_id, text)

    def set_selection(self, selection, *, notify=True):
        selection_id = self.active_selection_id
        if selection is not None and self.page_id is not None:
            entries = self._entries.setdefault(self.page_id, {})
            if selection_id is None:
                selection_id = self._next_selection_id(self.page_id)
                entries[selection_id] = SelectionBoxEntry(selection_id, "", selection)
                self.entries_changed.emit()
            else:
                # 已有活动盒框：把新几何写回这个盒框（否则坐标编辑会被静默丢弃）。
                entries[selection_id] = replace(entries[selection_id], selection=selection)
        elif selection is None:
            selection_id = None
        self._set_active_entry(selection_id, notify=notify)

    def commit_edits(self):
        if self._syncing or self.selection is None:
            return False
        try:
            selection = replace(self.selection, bounds=self.popup.read_bounds(len(self.selection.bounds)))
        except ValueError as exc:
            self.popup.set_error(str(exc))
            return False
        changed = selection != self.selection
        self.set_selection(selection, notify=changed)
        return True

    # ------------------------------------------------------------------ 清理
    def deactivate(self):
        """工具关闭 / 视图失焦：收起浮窗并停用，各页盒框留着。"""
        self.popup.hide()
        self.enabled = False
        self.page_id = None
        self.selection = None
        self._context = None
        self._e_flip = False
        self._sync_popup()

    def clear(self):
        self.deactivate()
        self._entries.clear()
        self._active_ids.clear()

    def remove_page(self, page_id):
        self._entries.pop(page_id, None)
        self._active_ids.pop(page_id, None)
        if self.page_id == page_id:
            self.deactivate()
