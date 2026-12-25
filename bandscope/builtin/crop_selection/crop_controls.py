"""裁剪工具的范围浮窗与控制器。

裁剪工具每页最多一个无编号草稿。曲线页只提供横轴裁剪，2D 和 3D 页还可置空。
浮窗基类 FloatingBoundsPopup 只管界面（标题行、六个数值输入、错误提示、拖动、
让位与按视图记忆位置）；「框选工具」在 selection_box_controls 里复用它。
"""
from dataclasses import replace

from PyQt5.QtCore import QObject, Qt, pyqtSignal
from PyQt5.QtGui import QCursor
from PyQt5.QtWidgets import QPushButton

import bandscope.ui.theme as theme
from bandscope.builtin.crop_selection.model import CURVE_VIEWS, default_crop_selection
from bandscope.core.crop_model import reorient_volume_selection
from bandscope.ui.floating_bounds_popup import FloatingBoundsPopup, POPUP_MARGIN


class CropPopup(FloatingBoundsPopup):
    """根据当前页切换坐标输入项和可执行的操作。"""

    #: 发出 "crop" 或 "erase"：点了哪个按钮就执行哪个操作。
    apply_requested = pyqtSignal(str)
    cancel_requested = pyqtSignal()

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setObjectName("crop_popup")
        self.set_title("裁剪范围")
        self.crop_button = QPushButton("裁剪", self)
        self.crop_button.setFixedHeight(34)
        theme.style_push_button(self.crop_button, "primary")
        self.crop_button.clicked.connect(lambda: self.apply_requested.emit("crop"))
        self.actions_layout.addWidget(self.crop_button, 1)
        self.erase_button = QPushButton("置空", self)
        self.erase_button.setFixedHeight(34)
        theme.style_push_button(self.erase_button, "secondary")
        self.erase_button.clicked.connect(lambda: self.apply_requested.emit("erase"))
        self.actions_layout.addWidget(self.erase_button, 1)
        self.set_selection(None)

    def set_selection(self, selection):
        self._curve_mode = selection is not None and selection.view in CURVE_VIEWS
        for widget in (*self.labels[2:], *self.edits[2:], self.erase_button):
            widget.setVisible(not self._curve_mode)
        self.set_title("裁剪范围（原始坐标）" if self._curve_mode and selection.e_flip else "裁剪范围")
        self.set_bounds(selection)
        self.crop_button.setEnabled(selection is not None)
        self.erase_button.setEnabled(selection is not None and not self._curve_mode)

    def keyPressEvent(self, event):
        if self._curve_mode and event.key() == Qt.Key_Escape:
            self.cancel_requested.emit()
            event.accept()
            return
        super().keyPressEvent(event)


class CropController(QObject):
    """裁剪工具：每页最多一个无编号草稿，浮窗里选「裁剪」或「置空」后执行。

    草稿按页保存（页面重渲染时原样恢复）；工具关闭或视图失焦时 deactivate() 收起
    浮窗并停用，但不清草稿——回到那一页再开工具，盒框还在。
    """

    selection_changed = pyqtSignal()
    #: 发出 "crop" 或 "erase"。
    apply_requested = pyqtSignal(str)

    def __init__(self, parent=None):
        super().__init__(parent)
        self.popup = CropPopup(parent)
        self.cursor = QCursor(Qt.CrossCursor)
        self.enabled = False
        self.page_id = None
        self.selection = None
        self._drafts = {}
        self._context = None
        self._e_flip = False
        self._syncing = False
        self.popup.edited.connect(self.commit_edits)
        self.popup.apply_requested.connect(self._apply)

    # ------------------------------------------------------------------ 读取
    def selection_for_page(self, page_id=None):
        page_id = self.page_id if page_id is None else page_id
        return self._drafts.get(page_id)

    def has_draft(self, page_id=None):
        return self.selection_for_page(page_id) is not None

    # ------------------------------------------------------------------ 内部
    def _sync_popup(self):
        self._syncing = True
        try:
            self.popup.set_selection(self.selection)
        finally:
            self._syncing = False

    def _set_selection(self, selection, *, notify=True):
        if self.page_id is not None:
            if selection is None:
                self._drafts.pop(self.page_id, None)
            else:
                self._drafts[self.page_id] = selection
        self.selection = selection
        self._sync_popup()
        if notify:
            self.selection_changed.emit()

    # ------------------------------------------------------------------ 页面与草稿
    def activate(self, page_id, context, *, e_flip=False):
        """切到这一页：恢复它已有的草稿；没有草稿就留空（工具开启时再生成）。"""
        if self.page_id != page_id:
            self.popup.hide()
        self.page_id = page_id
        if context is not None:
            self._context = context
        self._e_flip = e_flip
        saved = self._drafts.get(page_id)
        default = default_crop_selection(context, e_flip=e_flip)
        if saved is not None and default is not None:
            if (saved.view, saved.axes) != (default.view, default.axes):
                # 页面已经换成另一种视图 / 坐标轴：旧草稿不再适用。
                self._drafts.pop(page_id, None)
                saved = None
            else:
                saved = reorient_volume_selection(context, saved, e_flip)
        self._set_selection(saved, notify=False)

    def ensure_draft(self):
        """保证当前页有草稿；没有就按页面上下文生成一个（只在工具开启时调用）。"""
        if self.selection is not None or self.page_id is None or self._context is None:
            return self.selection
        selection = default_crop_selection(self._context, e_flip=self._e_flip)
        if selection is None:
            return None
        self._set_selection(selection)
        return selection

    def set_selection(self, selection, *, notify=True):
        self._set_selection(selection, notify=notify)

    def update_selection(self, selection, *, notify=True):
        self._set_selection(selection, notify=notify)

    def commit_edits(self):
        if self._syncing or self.selection is None:
            return False
        try:
            bounds = self.popup.read_bounds(len(self.selection.bounds))
            if self.selection.view in CURVE_VIEWS:
                # 未编辑的边界不经过浮窗的显示精度舍入，避免丢掉端点样本。
                bounds = tuple(
                    old if edit.text() == format(old, ".12g") else value
                    for old, value, edit in zip(self.selection.bounds, bounds, self.popup.edits)
                )
            selection = replace(self.selection, bounds=bounds)
        except ValueError as exc:
            self.popup.set_error(str(exc))
            return False
        changed = selection != self.selection
        self._set_selection(selection, notify=changed)
        return True

    def _apply(self, operation):
        if self.commit_edits():
            self.apply_requested.emit(operation)

    # ------------------------------------------------------------------ 几何换算（定标 / 改轴）
    def geometry_snapshot(self, page_ids):
        """记录指定页面的草稿，供换算失败或事务回滚时恢复。"""
        return {page_id: self._drafts.get(page_id) for page_id in page_ids or ()}

    def _refresh_active_draft(self, changed_pages):
        if self.page_id is not None and self.page_id in changed_pages:
            self.selection = self._drafts.get(self.page_id)
            self._sync_popup()
            self.selection_changed.emit()

    def restore_drafts(self, snapshot):
        if not isinstance(snapshot, dict):
            return
        changed_pages = []
        for page_id, value in snapshot.items():
            current = self._drafts.get(page_id)
            if value is None:
                if page_id in self._drafts:
                    self._drafts.pop(page_id, None)
                    changed_pages.append(page_id)
            elif current != value:
                self._drafts[page_id] = value
                changed_pages.append(page_id)
        self._refresh_active_draft(changed_pages)

    def remap_drafts(self, page_ids, mapper, *, clear=False):
        pages = list(page_ids or ())
        snapshot = self.geometry_snapshot(pages)
        remapped = 0
        cleared = 0
        changed_pages = []
        try:
            for page_id in pages:
                draft = self._drafts.get(page_id)
                if draft is None:
                    continue
                if clear:
                    self._drafts.pop(page_id, None)
                    cleared += 1
                    changed_pages.append(page_id)
                    continue
                updated = mapper(draft)
                if updated != draft:
                    self._drafts[page_id] = updated
                    remapped += 1
                    changed_pages.append(page_id)
        except Exception:
            self.restore_drafts(snapshot)
            raise
        self._refresh_active_draft(changed_pages)
        return {"snapshot": snapshot, "remapped": remapped, "cleared": cleared}

    # ------------------------------------------------------------------ 清理
    def deactivate(self):
        """工具关闭 / 视图失焦：收起浮窗并停用，页面草稿留着。"""
        self.popup.hide()
        self.enabled = False
        self.page_id = None
        self.selection = None
        self._context = None
        self._e_flip = False
        self._sync_popup()

    def clear(self):
        self.deactivate()
        self._drafts.clear()

    def remove_page(self, page_id):
        self._drafts.pop(page_id, None)
        if self.page_id == page_id:
            self.deactivate()

    def dispose(self):
        """插件停用：收起控制器并销毁浮窗（草稿随插件实例释放）。"""
        self.deactivate()
        self._drafts.clear()
        self.popup.dispose()
