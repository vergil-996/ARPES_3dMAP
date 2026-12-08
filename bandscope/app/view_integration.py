# -*- coding: utf-8 -*-
"""视图网格与宿主之间的胶水：快照抓取、提示与分组页切源。

视图↔页面的绑定由 ``ResultWorkspace`` 自己维护；本模块只做宿主才知道的事：
把活动视图最后一次渲染抓成静态快照、分组页投放时先切数据源、拖入被拒时给出提示。
"""
import time

import numpy as np
from PyQt5.QtCore import QTimer
from PyQt5.QtGui import QImage, QPixmap
from PyQt5.QtWidgets import QMessageBox

#: 视图数量上限对应的提示文案（拖入与新建结果页共用）。
MAX_VIEWS_MESSAGE = "最多 6 个视图"
LIMIT_TITLE = "无法新增视图"
LIMIT_SUGGESTION = "请先关闭一个视图（× 只关视图、不删页面），再从左侧页面树把它拖入右侧。"
#: 轮询宿主「精确帧已就绪」的间隔，以及遮罩最长保留时间。
COVER_POLL_MS = 30
COVER_MAX_HOLD_S = 2.5


class ViewWorkspaceController:
    """把 ``ViewGrid`` 的信号接到宿主：点选激活、拖入建视图、关闭与交换。"""

    def __init__(self, host, workspace, *, snapshot_provider=None):
        self.host = host
        self.workspace = workspace
        #: 测试可注入假实现；默认从宿主的唯一渲染栈抓图。
        self.snapshot_provider = snapshot_provider

        grid = workspace.view_grid
        grid.page_drop_requested.connect(self.on_page_drop_requested)
        grid.view_clicked.connect(self.on_view_clicked)
        workspace.page_closed.connect(self.on_page_closed)
        workspace.source_tree_changed.connect(self.refresh_all_views)
        workspace.view_open_rejected.connect(self.on_view_open_rejected)
        workspace.view_activated.connect(self._on_view_activated)
        deactivating = getattr(workspace, "view_deactivating", None)
        if deactivating is not None:
            deactivating.connect(self.on_view_deactivating)

        # 实时画布由宿主放行：渲染没完成前不能放回新格，否则会露出上一个页面的画面。
        grid.set_pending_fallback_enabled(False)
        # 定时器挂在网格上：工作区销毁时一起销毁，不会继续回调已删除的控件。
        self._cover_timer = QTimer(grid)
        self._cover_timer.setInterval(COVER_POLL_MS)
        self._cover_timer.timeout.connect(self._poll_cover)
        self._cover_deadline = 0.0
        self._refresh_timer = QTimer(grid)
        self._refresh_timer.setInterval(COVER_POLL_MS)
        self._refresh_timer.timeout.connect(self._poll_refresh)
        self._refresh_queue = []
        self._refresh_restore = None
        self._refreshing = False
        self._refresh_deadline = 0.0

    # ------------------------------------------------------------------ 拖入
    def on_page_drop_requested(self, page_id):
        """树 / 分组拖到右侧：普通页直接建视图，分组页先切到它所属的数据源。"""
        workspace = self.workspace
        spec = workspace.page_by_id(page_id)
        if spec is None:
            return
        if spec.group_id is None:
            self._capture_active_before_switch()
            self._open_view_for_page(page_id)
            self._notify_canvas_layout()
            return

        # 分组页属于另一份数据源：切源是同步事务，返回后目标页即为当前页。
        # 期间关掉「重绑活动视图」，否则切源会把活动视图直接换成这一页。
        workspace.set_view_rebind_enabled(False)
        try:
            switch = getattr(self.host, "_on_group_page_activation_requested", None)
            if callable(switch):
                switch(page_id)
        finally:
            workspace.set_view_rebind_enabled(True)
        if workspace.page_by_id(page_id) is None:
            return
        self._capture_active_before_switch()
        self._open_view_for_page(page_id)
        self._notify_canvas_layout()

    def _open_view_for_page(self, page_id):
        """拖入建视图；页面没有因此重新激活时补一次渲染。

        宿主只在页面激活时刷新。新建的视图正好绑定当前页（视图全关掉后再拖入、
        拖入刚切源过来的分组页）时没有任何渲染，新格子就是空的。
        """
        workspace = self.workspace
        previous = workspace.active_view_id
        before = workspace.activation_counter
        view_id = workspace.open_view_for_page(page_id)
        if (
            view_id is not None
            and view_id != previous
            and workspace.activation_counter == before
        ):
            self._request_host_render()
        return view_id

    def _request_host_render(self):
        """让宿主把当前页渲染进活动视图的渲染面（页面没换、宿主不会自己刷新的场合）。"""
        refresh = getattr(self.host, "global_refresh", None)
        if callable(refresh):
            refresh()

    # ------------------------------------------------------------------ 点选
    def on_view_clicked(self, view_id):
        """点哪个视图就控制哪个：先给旧活动视图留快照，再切活动视图。"""
        workspace = self.workspace
        previous = workspace.active_view_id
        if previous is not None and previous != view_id:
            self.capture_snapshot(previous)
        before = workspace.activation_counter
        if not workspace.activate_view(view_id):
            return
        if view_id != previous and workspace.activation_counter == before:
            # 同上：页面没换，宿主不会刷新；渲染面还没画过就是空的。
            self._request_host_render()
        self._notify_canvas_layout()

    def on_page_closed(self, page_id):
        """页面被删 / 源关闭：引用它的视图随之关闭（工作区内部也会兜底）。"""
        self.workspace.close_views_for_page(page_id)

    def on_view_open_rejected(self, page_id, reason):
        if reason != "max_views":
            return
        show = getattr(self.host, "_show_message", None)
        if callable(show):
            show(LIMIT_TITLE, self._limit_message(page_id), QMessageBox.Warning)

    def _limit_message(self, page_id):
        """达到视图上限时的提示：说明结果页是否已生成，并给出下一步建议。"""
        spec = None
        getter = getattr(self.workspace, "page_by_id", None)
        if callable(getter):
            try:
                spec = getter(page_id)
            except Exception:
                spec = None
        title = str(getattr(spec, "title", "") or "")
        if title:
            return (
                f"已达到 {MAX_VIEWS_MESSAGE}上限，结果页「{title}」已生成但未打开。{LIMIT_SUGGESTION}"
            )
        return f"已达到 {MAX_VIEWS_MESSAGE}上限。{LIMIT_SUGGESTION}"

    def on_view_deactivating(self, view_id):
        """视图即将失焦：宿主先落盘旧页状态、记住工具条状态并让工具条淡出。"""
        hook = getattr(self.host, "_on_view_about_to_blur", None)
        if not callable(hook):
            return
        try:
            hook(view_id)
        except Exception as exc:
            print(f"View blur hook failed: {type(exc).__name__}: {exc}")

    # ------------------------------------------------------------------ 过渡
    def shutdown(self):
        """停掉轮询；网格或定时器已经销毁时静默忽略。"""
        try:
            self._cover_timer.stop()
        except RuntimeError:
            pass

    def _on_view_activated(self, _view_id):
        """活动视图换了：网格已经收起实时画布，这里等宿主把新页面渲染完再放回新格。"""
        hook = getattr(self.host, "_on_view_focused", None)
        if callable(hook):
            try:
                hook(_view_id)
            except Exception as exc:
                print(f"View focus hook failed: {type(exc).__name__}: {exc}")
        self._cover_deadline = time.monotonic() + COVER_MAX_HOLD_S
        try:
            if not self._cover_timer.isActive():
                self._cover_timer.start()
        except RuntimeError:
            pass

    def _poll_cover(self):
        try:
            if not self._exact_ready() and time.monotonic() < self._cover_deadline:
                return
            self._cover_timer.stop()
            self.workspace.view_grid.end_pending()
            # 画布刚放回新格：让宿主重定位浮层并补一次渲染。
            self._notify_canvas_layout()
        except RuntimeError:
            # 网格 / 定时器已被销毁：没有可放行的画布，直接收手。
            self.shutdown()

    # ------------------------------------------------------------------ 全量重渲染
    def refresh_all_views(self):
        """全局原因（换源 / 换后端 / 换主题）后把所有视图都重渲染一遍。

        逐个激活、等宿主渲染完再换下一个，最后回到原来的活动视图。
        """
        workspace = self.workspace
        if self._refreshing or len(workspace.view_order) < 2:
            return
        self._refreshing = True
        self._set_bulk_refresh(True)
        self._refresh_queue = [
            view_id
            for view_id in workspace.view_order
            if view_id != workspace.active_view_id
        ]
        self._refresh_restore = workspace.active_view_id
        self._advance_refresh()

    def _advance_refresh(self):
        workspace = self.workspace
        if not self._refresh_queue:
            restore = self._refresh_restore
            self._refresh_restore = None
            self._refreshing = False
            self._set_bulk_refresh(False)
            if restore is not None and restore in workspace.views:
                workspace.activate_view(restore)
            return
        view_id = self._refresh_queue.pop(0)
        if view_id not in workspace.views:
            self._advance_refresh()
            return
        workspace.activate_view(view_id)
        if self._exact_ready():
            # 宿主已经同步渲染完：直接继续下一个，不必等定时器。
            self._advance_refresh()
            return
        self._refresh_deadline = time.monotonic() + 3.0
        try:
            if not self._refresh_timer.isActive():
                self._refresh_timer.start()
        except RuntimeError:
            self._refreshing = False

    def _set_bulk_refresh(self, active):
        """批量重渲染期间不做工具条淡入淡出，也不自动重开浮层。"""
        try:
            self.host.__dict__["_view_bulk_refresh"] = bool(active)
        except Exception:
            pass

    def _poll_refresh(self):
        try:
            if not self._exact_ready() and time.monotonic() < self._refresh_deadline:
                return
            self._refresh_timer.stop()
            self._advance_refresh()
        except RuntimeError:
            # 网格 / 定时器已被销毁：没有可重渲染的视图了。
            self._refreshing = False
            self._set_bulk_refresh(False)

    # ------------------------------------------------------------------ 快照
    def capture_snapshot(self, view_id):
        """把当前渲染栈上的画面抓成静态快照；抓不到就留空快照，绝不抛异常。"""
        workspace = self.workspace
        if view_id not in workspace.views:
            return
        try:
            pixmap = self._grab_stage()
        except Exception:
            # 没有 OpenGL、渲染窗口忙或截图失败：留空快照。
            pixmap = None
        workspace.set_view_snapshot(view_id, pixmap)

    def _capture_active_before_switch(self):
        active = self.workspace.active_view_id
        if active is not None:
            self.capture_snapshot(active)

    def _exact_ready(self) -> bool:
        return bool(getattr(self.host, "_render_exact_ready", True))

    def _grab_stage(self):
        if self.snapshot_provider is not None:
            return self.snapshot_provider()
        stage = getattr(self.host, "left_display_stack", None)
        if stage is None:
            return None
        widget = stage.currentWidget()
        if widget is None:
            return None
        plotter = getattr(self.host, "plotter", None)
        if plotter is not None and widget is plotter:
            return self._plotter_pixmap(plotter)
        grab = getattr(widget, "grab", None)
        return grab() if callable(grab) else None

    @staticmethod
    def _plotter_pixmap(plotter):
        """三维画布：``screenshot(return_img=True)`` 返回 ndarray，不写文件。"""
        image = plotter.screenshot(return_img=True)
        if image is None:
            return None
        array = np.ascontiguousarray(np.asarray(image))
        if array.ndim != 3 or array.shape[0] <= 0 or array.shape[1] <= 0:
            return None
        height, width, channels = array.shape
        if channels == 4:
            qimage = QImage(
                array.data, width, height, 4 * width, QImage.Format_RGBA8888
            )
        elif channels == 3:
            qimage = QImage(
                array.data, width, height, 3 * width, QImage.Format_RGB888
            )
        else:
            return None
        return QPixmap.fromImage(qimage.copy())

    def _notify_canvas_layout(self):
        """渲染栈换格之后让浮层工具条重新定位（宿主内部会合并刷新）。"""
        handler = getattr(self.host, "_on_canvas_layout_changed", None)
        if callable(handler):
            handler()
