# -*- coding: utf-8 -*-
"""每个视图自己的渲染面与交互状态。

第二期起，一个视图就是一套独立的实时画布：三维画布、二维画布、空白页各一份，
体渲染会话也挂在自己的三维画布上。主窗口通过属性取「当前活动视图那一套」，
所以既有代码里大量 self.plotter / self.canvas_2d / self.ax_2d 不需要改写。

第三期起，交互对象也按视图持有：3D 交互盒框（含叠加渲染器与 Z 标号）、2D 选框、
局部增强框与轮廓、路径草稿、工具条状态、Z 轴旋转预览角都挂在 ViewInteraction
上，宿主属性读到的是当前活动视图那一份。失焦不清除——旧视图的盒框与轮廓保持
可见、只是不再接收鼠标；渲染面换主（复用池 / 停靠接手）时 reset() 清空。

只有活动视图接收鼠标事件：非活动视图的渲染面设成鼠标穿透，点它就是激活它。
"""
from dataclasses import MISSING, dataclass, field, fields
from typing import Any, Dict, List, Optional

from PyQt5.QtCore import Qt


@dataclass
class ViewInteraction:
    """挂在某一套渲染面上的交互对象与模式状态。

    宿主属性（_crop_box_widgets / axis_crop_selectors / _enhancement_box_widget 等）
    通过 INTERACTION_ATTRS 指到这里；字段名与宿主属性名一一对应（去掉前导下划线）。
    """

    # ---- 3D 裁剪 / 裁空交互盒
    crop_box_widgets: Dict[int, Any] = field(default_factory=dict)
    crop_box_widget_ids: Dict[int, int] = field(default_factory=dict)
    crop_box_signatures: Dict[int, Any] = field(default_factory=dict)
    crop_box_syncing_ids: set = field(default_factory=set)
    crop_box_renderer: Any = None
    crop_box_label_actors: Dict[int, Any] = field(default_factory=dict)
    crop_box_widget: Any = None
    box_bounds_signature: Any = None
    box_interacting: bool = False
    orig_volume_opacity: Any = None
    # ---- 2D 框选
    axis_crop_selectors: Dict[int, Any] = field(default_factory=dict)
    axis_crop_gesture_coordinator: Any = None
    axis_crop_selector: Any = None
    axis_crop_overlay: Any = None
    # ---- 局部增强
    enhancement_selector: Any = None
    enhancement_box_widget: Any = None
    enhancement_artists: List[Any] = field(default_factory=list)
    enhancement_actors: List[Any] = field(default_factory=list)
    enhancement_actor_regions: Dict[Any, Any] = field(default_factory=dict)
    enhancement_colorbars: List[Any] = field(default_factory=list)
    enhancement_scalar_bars: List[Any] = field(default_factory=list)
    enhancement_scalar_bar_records: List[Any] = field(default_factory=list)
    enhancement_draw_key: Any = None
    enhancement_box_signature: Any = None
    enhancement_bar_signature: Any = None
    enhancement_dragging: bool = False
    enhancement_building: bool = False
    enhancement_context_target: Any = None
    # ---- 折线路径切片草稿
    path_draft_artists: List[Any] = field(default_factory=list)
    # ---- 悬挂工具条与浮层（失焦记住、聚焦恢复）
    toolbar_state: Dict[str, Any] = field(default_factory=dict)
    #: 当前工具模式：none / crop / box_select（裁剪与框选互斥，永不同时生效）。
    active_box_mode: str = "none"
    crop_popup_visible: bool = False
    crop_popup_position: Any = None
    selection_popup_visible: bool = False
    selection_popup_position: Any = None
    #: 左键轻点待定状态：按下时的全局坐标；抬起时位移不超过阈值才算轻点。
    box_click_press: Any = None
    # ---- Z 轴旋转预览
    rendered_rotation_angle: float = 0.0
    actor_preview_rotation_angle: Any = None

    def reset(self, surfaces=None):
        """渲染面换主（复用池 / 停靠接手 / 关视图）时清空。

        摘掉盒框控件与叠加渲染器、销毁选框、清掉 artist / actor 引用；任何一步
        失败都静默忽略——控件可能已经随渲染面销毁，不能抛到 UI 线程。
        """
        plotter = getattr(surfaces, "plotter", None)
        widgets = list(self.crop_box_widgets.values()) + [self.enhancement_box_widget]
        for widget in widgets:
            if widget is None:
                continue
            try:
                widget.Off()
            except Exception:
                pass
            if plotter is not None:
                try:
                    if widget in plotter.box_widgets:
                        plotter.box_widgets.remove(widget)
                except Exception:
                    pass
        renderer = self.crop_box_renderer
        window = getattr(plotter, "ren_win", None)
        if renderer is not None and window is not None:
            try:
                window.RemoveRenderer(renderer)
            except Exception:
                pass
        coordinator = self.axis_crop_gesture_coordinator
        if coordinator is not None:
            try:
                coordinator.set_selectors(())
            except Exception:
                pass
        selectors = list(self.axis_crop_selectors.values())
        selectors.extend((self.axis_crop_selector, self.enhancement_selector))
        for selector in selectors:
            if selector is None:
                continue
            try:
                selector.dispose()
            except Exception:
                pass
        for artist in list(self.enhancement_artists) + list(self.path_draft_artists):
            try:
                if getattr(artist, "axes", None) is not None:
                    artist.remove()
            except Exception:
                pass
        overlay_artist = self.axis_crop_overlay
        if overlay_artist is not None:
            try:
                overlay_artist.remove()
            except Exception:
                pass
        for colorbar in list(self.enhancement_colorbars):
            try:
                colorbar.remove()
            except Exception:
                pass
        if plotter is not None:
            for title in list(self.enhancement_scalar_bars):
                try:
                    plotter.remove_scalar_bar(title, render=False)
                except Exception:
                    pass
            for name in list(self.enhancement_actors):
                try:
                    plotter.remove_actor(name, render=False)
                except Exception:
                    pass
        fresh = ViewInteraction()
        for spec in fields(self):
            setattr(self, spec.name, getattr(fresh, spec.name))


def interaction_default(field_name):
    """ViewInteraction 某字段的初始值（无渲染面时的回退默认值）。"""
    for spec in fields(ViewInteraction):
        if spec.name != field_name:
            continue
        if spec.default_factory is not MISSING:
            return spec.default_factory()
        if spec.default is not MISSING:
            return spec.default
        return None
    return None


@dataclass
class ViewSurfaces:
    """一个视图的渲染面与挂在它上面的控件。"""

    view_id: Optional[str]
    stack: Any
    plotter: Any
    fig: Any
    canvas_2d: Any
    ax_2d: Any
    blank: Any
    volume_session: Any
    orientation_marker: Any = None
    axis_crop_canvas_cid: Any = None
    plot_coordinate_tooltip: Any = None
    axis_title_controller: Any = None
    canvas_tool_overlay: Any = None
    slice_locator: Any = None
    camera_observer_id: Any = None
    camera_interaction_observer_id: Any = None
    #: 新接手的渲染面第一次出三维体积时要重新取景：新建画布的相机停在 VTK 默认
    #: 位置（落在数据体包围盒内部），不取景的话数据体整个在视野外。
    pending_default_camera: bool = True
    #: 这一套渲染面自己的交互对象（盒框、选框、增强框、工具条状态……）。
    interaction: ViewInteraction = field(default_factory=ViewInteraction)
    #: 聚焦标记：整格强调色描边由网格的单元格（ViewCellBody）画，这里只记状态。
    focused: bool = False
    #: 挂在这一套渲染面上的观察者 / 连接；销毁时逐个清理。
    cleanup: List[Any] = field(default_factory=list)
    #: 这个视图专属的体数据入场叠加层，第一次播放时懒创建；换主 / 销毁时解绑。
    intro_overlay: Any = None
    #: 这个视图上一次三维渲染的页面规格；切焦时用它判断「上一 3D 页」。
    last_3d_spec: Any = None

    def set_interactive(self, enabled: bool):
        """只有活动视图接收鼠标事件；非活动视图点一下就是激活它。"""
        for widget in (self.stack, self.plotter, self.canvas_2d):
            if widget is None:
                continue
            widget.setAttribute(Qt.WA_TransparentForMouseEvents, not enabled)

    def set_focused(self, focused: bool):
        """聚焦状态：整格描边由网格单元格按活动视图画；工具条显隐由宿主钩子驱动。"""
        self.focused = bool(focused)
        overlay = self.canvas_tool_overlay
        if not self.focused or overlay is None:
            return
        try:
            # 聚焦视图的工具条（顶层浮窗）提到最前，盖过其它工具窗口；
            # 有别的顶层窗口在前时不让位。
            raise_clear = getattr(overlay, "raise_if_clear", None)
            (raise_clear or overlay.raise_)()
        except Exception:
            # 只是层级：提不上去不能影响视图切换。
            pass

    def teardown(self):
        """销毁这一套渲染面。"""
        try:
            self.interaction.reset(self)
        except Exception:
            pass
        for action in reversed(self.cleanup):
            try:
                action()
            except Exception:
                pass
        self.cleanup.clear()
        for widget in (self.plotter, self.canvas_2d, self.blank, self.stack):
            if widget is None:
                continue
            try:
                widget.setParent(None)
                widget.deleteLater()
            except Exception:
                pass
