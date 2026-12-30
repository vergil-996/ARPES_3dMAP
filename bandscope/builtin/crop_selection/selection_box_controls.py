"""框选工具的浮窗与控制器。

与裁剪工具完全独立：每个结果页有自己的编号池（从 1 起分配 Z1、Z2……，删除后空出的
最小正整数由下一次新建复填），每个盒框可以在浮窗里改名，「移除选区」只在这里出现。

条目与活动编号存放在 :mod:`bandscope.core.page_selections` 的纯数据对象里（不依赖
Qt）；本模块只负责上下文、浮窗与信号，对调用方保留按页读写的现有入口。
"""
from dataclasses import replace

from PyQt5.QtCore import QObject, Qt, pyqtSignal
from PyQt5.QtGui import QCursor
from PyQt5.QtWidgets import QHBoxLayout, QLabel, QLineEdit, QPushButton

import bandscope.ui.theme as theme
from bandscope.core.crop_model import reorient_volume_selection, selection_for_context
from bandscope.core.page_selections import PageSelections, SelectionBoxEntry
from bandscope.builtin.crop_selection.crop_controls import FloatingBoundsPopup


_USE_CACHED_E_FLIP = object()
#: 区域名称的最大长度：标号要画在画布上，太长会盖住数据。
NAME_MAX_LENGTH = 40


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

    条目与活动编号由 :class:`~bandscope.core.page_selections.PageSelections` 保存，
    同一主窗口里打开的各数据源共用这一份记录：切页、切源都不搬运数据，凭页面 ID
    就能找回。selection_changed 只在活动盒框的几何 / 归属变化时发出；增删盒框与
    改名另发 entries_changed，宿主据此重画标号。
    """

    selection_changed = pyqtSignal()
    entries_changed = pyqtSignal()
    # 两个显示信号可能同时发出，重绘和同步控制器也会触发。正式变更单独通知一次。
    committed = pyqtSignal(str, str)

    def __init__(self, parent=None, page_selections=None, *, prepare_edit=None):
        super().__init__(parent)
        self.popup = SelectionBoxPopup(parent)
        self.cursor = QCursor(Qt.CrossCursor)
        self.enabled = False
        self.page_id = None
        self.selection = None
        self.preview_id = None
        self._prepare_edit = prepare_edit
        #: 页级选区记录；不给就自己建一份（独立使用、单元测试都是这种）。
        self.page_selections = (
            page_selections if page_selections is not None else PageSelections()
        )
        self._context = None
        self._e_flip = False
        self._syncing = False
        self.popup.edited.connect(self.commit_edits)
        self.popup.remove_requested.connect(self._remove_active)
        self.popup.name_edited.connect(self._on_name_edited)

    # ------------------------------------------------------------------ 读取
    def _page_id(self, page_id=None):
        return self.page_id if page_id is None else page_id

    @property
    def active_selection_id(self):
        if self.preview_id is not None:
            return self.preview_id
        return self.page_selections.active_id(self.page_id)

    def entries_for_page(self, page_id=None):
        return self.page_selections.entries_for_page(self._page_id(page_id))

    def selections_for_page(self, page_id=None):
        """(编号, 选区) 对：与旧裁剪控制器的读取口径一致，下游消费方直接用。"""
        return self.page_selections.selections_for_page(self._page_id(page_id))

    def entry(self, selection_id, page_id=None):
        return self.page_selections.entry(self._page_id(page_id), selection_id)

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
        self.preview_id = None
        if self.page_id is not None:
            self.page_selections.set_active(self.page_id, selection_id)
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
        entries = self.entries_for_page(page_id)
        default = selection_for_context(context, e_flip=e_flip) if context is not None else None
        if default is not None and entries:
            # 页面换了视图 / 坐标轴：旧盒框不再适用，整页清掉。
            stale = any(
                entry.selection is None
                or (entry.selection.view, entry.selection.axes) != (default.view, default.axes)
                for entry in entries
            )
            if stale:
                self.page_selections.clear_page(page_id)
                entries = ()
        selection_id = self.page_selections.active_id(page_id)
        if selection_id is None and entries:
            selection_id = entries[0].selection_id
        entry = self.entry(selection_id)
        if entry is not None and default is not None and entry.selection.e_flip != e_flip:
            self.page_selections.replace_selection(
                page_id, selection_id,
                reorient_volume_selection(context, entry.selection, e_flip),
            )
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
        selection = self._default_selection(context, e_flip, len(self.entries_for_page()))
        if selection is None:
            return None
        selection_id = self.page_selections.add(self.page_id, selection)
        self._set_active_entry(selection_id, notify=False)
        self.committed.emit(self.page_id, "add")
        self.selection_changed.emit()
        self.entries_changed.emit()
        return selection_id

    def activate_selection(self, selection_id, *, notify=True):
        if self.entry(selection_id) is None:
            return False
        changed = self.active_selection_id != selection_id
        self._set_active_entry(selection_id, notify=False)
        if notify:
            if changed:
                self.committed.emit(self.page_id, "activate")
            self.selection_changed.emit()
        return True

    def update_selection(self, selection_id, selection, *, notify=True):
        if not self.page_selections.replace_selection(self.page_id, selection_id, selection):
            return False
        if selection_id == self.active_selection_id:
            self._set_active_entry(selection_id, notify=False)
        if notify:
            self.committed.emit(self.page_id, "update")
            self.selection_changed.emit()
        return True

    def remove_selection(self, selection_id):
        was_active = selection_id == self.active_selection_id
        if not self.page_selections.remove(self.page_id, selection_id):
            return False
        if was_active:
            self._set_active_entry(self.page_selections.active_id(self.page_id), notify=False)
        self.committed.emit(self.page_id, "remove")
        self.selection_changed.emit()
        self.entries_changed.emit()
        return True

    def _remove_active(self):
        if self.remove_selection(self.active_selection_id):
            self.popup.hide()

    def set_name(self, selection_id, name):
        """改区域名称；空串表示恢复默认的 Z{编号}。"""
        if not self.page_selections.rename(self.page_id, selection_id, name):
            return False
        if selection_id == self.active_selection_id:
            self._syncing = True
            try:
                self.popup.set_entry(self.entry(selection_id))
            finally:
                self._syncing = False
        self.committed.emit(self.page_id, "rename")
        self.entries_changed.emit()
        return True

    def _on_name_edited(self, text):
        if self._syncing:
            return
        self.set_name(self.active_selection_id, text)

    def set_selection(self, selection, *, notify=True):
        selection_id = self.active_selection_id
        changed = self.selection != selection
        if selection is not None and self.page_id is not None:
            if selection_id is None:
                selection_id = self.page_selections.add(self.page_id, selection)
                self.entries_changed.emit()
            else:
                # 已有活动盒框：把新几何写回这个盒框（否则坐标编辑会被静默丢弃）。
                self.page_selections.replace_selection(self.page_id, selection_id, selection)
        elif selection is None:
            selection_id = None
        self._set_active_entry(selection_id, notify=False)
        if notify:
            if changed and self.page_id is not None:
                self.committed.emit(self.page_id, "update")
            self.selection_changed.emit()

    def commit_edits(self):
        if self._syncing or self.selection is None:
            return False
        try:
            selection = replace(self.selection, bounds=self.popup.read_bounds(len(self.selection.bounds)))
        except ValueError as exc:
            self.popup.set_error(str(exc))
            return False
        changed = selection != self.selection
        if changed and self._prepare_edit is not None:
            selection = self._prepare_edit(self.page_id, selection)
            if selection is None:
                return False
        self.set_selection(selection, notify=changed)
        return True

    # ------------------------------------------------------------------ 几何换算（定标 / 改轴）
    def geometry_snapshot(self, page_ids):
        """记录指定页面的盒框条目、名称与活动编号，供回滚恢复。"""
        snapshot = {}
        for page_id in page_ids or ():
            entries = [
                (int(entry.selection_id), str(entry.name), entry.selection)
                for entry in self.page_selections.entries_for_page(page_id)
            ]
            snapshot[page_id] = {
                "entries": entries,
                "active_id": self.page_selections.active_id(page_id),
            }
        return snapshot

    def _refresh_after_geometry_change(self, changed_pages):
        if self.page_id is not None and self.page_id in changed_pages:
            self.preview_id = None
            active_id = self.page_selections.active_id(self.page_id)
            entry = self.page_selections.entry(self.page_id, active_id)
            self.selection = entry.selection if entry is not None else None
            self._sync_popup()
            self.selection_changed.emit()
            self.entries_changed.emit()

    def restore_page_selections(self, snapshot):
        if not isinstance(snapshot, dict):
            return
        changed_pages = []
        for page_id, state in snapshot.items():
            if not isinstance(state, dict):
                continue
            entries = list(state.get("entries") or ())
            changed = False
            desired = {int(selection_id) for selection_id, _name, _selection in entries}
            if any(self.page_selections.entry(page_id, sid) is None for sid in desired):
                # 清空后按原编号恢复，不能把有空洞的 Z2、Z3 重新排成 Z1、Z2。
                self.page_selections.restore_entries(page_id, entries, state.get("active_id"))
                changed_pages.append(page_id)
                continue
            for entry in list(self.page_selections.entries_for_page(page_id)):
                sid = int(entry.selection_id)
                if sid not in desired:
                    if self.page_selections.remove(page_id, sid):
                        changed = True
            for selection_id, name, selection in entries:
                sid = int(selection_id)
                existing = self.page_selections.entry(page_id, sid)
                if existing is not None:
                    if existing.selection != selection:
                        self.page_selections.replace_selection(page_id, sid, selection)
                        changed = True
                    if existing.name != str(name):
                        self.page_selections.rename(page_id, sid, str(name))
                        changed = True
            target_active = state.get("active_id")
            current_active = self.page_selections.active_id(page_id)
            if current_active != target_active:
                if target_active is None or self.page_selections.entry(page_id, target_active) is not None:
                    self.page_selections.set_active(page_id, target_active)
                    changed = True
            if changed:
                changed_pages.append(page_id)
        self._refresh_after_geometry_change(changed_pages)

    def remap_page_selections(self, page_ids, mapper, *, clear=False):
        pages = list(page_ids or ())
        snapshot = self.geometry_snapshot(pages)
        remapped = 0
        cleared = 0
        changed_pages = []
        try:
            for page_id in pages:
                entries = self.entries_for_page(page_id)
                if clear:
                    if entries or self.page_selections.active_id(page_id) is not None:
                        removed = len(entries)
                        self.page_selections.clear_page(page_id)
                        cleared += removed
                        changed_pages.append(page_id)
                    continue
                for entry in entries:
                    if entry.selection is None:
                        continue
                    updated = mapper(entry.selection)
                    if updated != entry.selection:
                        self.page_selections.replace_selection(
                            page_id, entry.selection_id, updated
                        )
                        remapped += 1
                        if page_id not in changed_pages:
                            changed_pages.append(page_id)
        except Exception:
            self.restore_page_selections(snapshot)
            raise
        self._refresh_after_geometry_change(changed_pages)
        return {"snapshot": snapshot, "remapped": remapped, "cleared": cleared}

    # ------------------------------------------------------------------ 清理
    def deactivate(self):
        """工具关闭 / 视图失焦：收起浮窗并停用，各页盒框留着。"""
        self.popup.hide()
        self.enabled = False
        self.page_id = None
        self.preview_id = None
        self.selection = None
        self._context = None
        self._e_flip = False
        self._sync_popup()

    def clear(self):
        self.deactivate()
        self.page_selections.clear()

    def remove_page(self, page_id):
        self.page_selections.clear_page(page_id)
        if self.page_id == page_id:
            self.deactivate()

    def dispose(self):
        """插件停用：收起控制器并销毁浮窗（页级条目随插件实例释放）。"""
        self.deactivate()
        self._prepare_edit = None
        self.popup.dispose()
