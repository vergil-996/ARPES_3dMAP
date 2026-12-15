import contextlib
import copy
import os
import re
import time
import traceback
import uuid
from collections.abc import Mapping

from bandscope.app.qt_bootstrap import configure_qt_plugin_path

configure_qt_plugin_path()

import numpy as np
import vtk
from PyQt5.QtCore import QEvent, QSettings, QSize, QTimer, Qt, pyqtSignal
from PyQt5.QtGui import QContextMenuEvent, QCursor, QKeySequence
from PyQt5.QtWidgets import (
    QApplication,
    QFrame,
    QHBoxLayout,
    QInputDialog,
    QLabel,
    QMenu,
    QMessageBox,
    QShortcut,
    QSizePolicy,
    QSplitter,
    QStackedWidget,
    QVBoxLayout,
    QWidget,
)
from bandscope.ui.mpl_canvas import BandScopeFigureCanvas as FigureCanvas
from matplotlib.figure import Figure
from pyvistaqt import QtInteractor
from scipy.io import savemat
from siui.components.tooltip import ToolTipWindow
from siui.core import SiGlobal

from bandscope.ui.file_dialogs import RememberingFileDialog as QFileDialog
import bandscope.ui.theme as theme
from bandscope.ui.axis_title_controller import (
    RESTORE_DEFAULT_TEXT,
    AxisTitleController,
    AxisTitleDialog,
    AxisTitleState,
    ThreeAxisTitlesDialog,
    axis_title_key,
)
from bandscope.ui.ui_controls import ActionButton
from bandscope.ui.canvas_overlay import CanvasToolOverlay
from bandscope.ui.camera_view_controls import (
    DEFAULT_AZIMUTH,
    DEFAULT_ELEVATION,
    DEFAULT_ROLL,
    CameraPose,
    pose_from_vectors,
    vectors_from_pose,
)
from bandscope.ui.crop_controls import CropController
from bandscope.ui.selection_box_controls import SelectionBoxController
from bandscope.ui.day_night_switch import DayNightSwitch
from bandscope.app.crop_integration import (
    CROP_BOX_KEY,
    CropInteractionMixin,
    active_page_cmap,
    capture_pending_transition_display,
    render_bounds_signature,
    transition_display_snapshot,
    transition_other_context,
)
from bandscope.app.edc_integration import EDC_SOURCE_KEY, EdcIntegrationMixin
from bandscope.app.path_slice_integration import PathSliceController
from bandscope.app.enhancement_integration import EnhancementInteractionMixin
from bandscope.app.source_workspace import SourceWorkspaceMixin
from bandscope.app.time_interval_integration import TimeIntervalMixin
from bandscope.app.blender_recipe_integration import BlenderRecipeMixin
from bandscope.app.view_recipe_integration import ViewRecipeMixin
from bandscope.app.slice_locator_integration import SliceLocatorMixin
from bandscope.core.crop_model import (
    CropSelection, apply_crop_regions, capture_selection_geometry,
    export_cropped_context, selection_grid_mask, selections_union_mask,
    waterfall_offsets,
)
from bandscope.core.analyzer_core import AnalyzerCore
from bandscope.core.axis_interval import AxisInterval, AxisSpace, nearest_index
from bandscope.core.axis_units import resolve_axis_unit
from bandscope.core.result_1d import (
    SOURCE_KIND_AXIS_KEYS,
    Result1DModel,
    ascending_xy,
    build_1d_data_export_payload,
    build_result_1d_model,
)
from bandscope.app.plugin_result_pages import (
    CURVES_PAGE_KIND,
    MAP_PAGE_KIND,
    MAP_VIEW,
    curves_context,
    map_context,
    map_data_payload,
    normalize_curves,
    normalize_map,
    value_label_text,
)
from bandscope.exporting import tabular_export
from bandscope.ui.axis_interval_controller import AxisIntervalController, IntervalEditMode
from bandscope.ui.blank_control_page import BlankControlPage
from bandscope.core.data_trans import convert as convert_mat_to_npz
from bandscope.exporting.publication_models import axis_label
from bandscope.ui.numeric_wheel import install_numeric_wheel_filter
from bandscope.ui.page_render_control import RenderControlPage
from bandscope.ui.plot_coordinate_tooltip import PlotCoordinateTooltip
from bandscope.processing.compute_backends import ArrayLRUCache, BackendManager
from bandscope.core.data_scope import (
    DataScopeDescriptor,
    ScopedDataVolume,
    ScopedSpatialArray,
    scoped_descriptor_from_array,
)
from bandscope.extensions.derived_host import (
    DERIVED_ACTION_KEY,
    DERIVED_PAGE_KIND,
    DERIVED_PARAMS_KEY,
    DERIVED_PLUGIN_KEY,
    DERIVED_SOURCE_KEY,
    synthetic_source_spec_from_params,
)
from bandscope.extensions.plugin_host import PluginSession
from bandscope.rendering.refresh_pipeline import ComputeJob, ComputeResult, RefreshCause, RefreshCoordinator, RefreshTarget, RenderQuality
from bandscope.rendering.render_core import VisualEngine, VolumeRenderSession
from bandscope.ui.result_workspace import (
    AnalysisPageSpec,
    PageRenameDialog,
    ResultWorkspace,
    unique_title_among,
)
from bandscope.app.view_integration import ViewWorkspaceController
from bandscope.app.view_surfaces_host import (
    ViewSurfacesMixin,
    display_stack_qss,
    install_interaction_properties,
    install_surface_properties,
)
from bandscope.ui.settings_dialog import SettingsDialog
from bandscope.core.display_style import new_render_quality, resolved_render_quality
from bandscope.ui.source_switcher import SourceSwitcherBar
from bandscope.ui.timeline_bar import TimelineBar
from bandscope.ui.toast import ToastManager
from bandscope.app_metadata import APP_NAME, APP_VERSION
from bandscope.updates.update_controller import UpdateController


#: ``_hold_plotter_render`` 用它区分「实例上原本没有 render 覆盖」。
_RENDER_ATTRIBUTE_MISSING = object()


def _skip_plotter_render(*_args, **_kwargs):
    """按住渲染期间的空实现：什么都不画。"""
    return None


@contextlib.contextmanager
def _hold_plotter_render(plotter):
    """``with`` 块内把 ``plotter.render`` 按成空操作，退出时原样还原。

    PyVista 的辅助步骤（标量条、相机复位、actor 增删）都经由 ``plotter.render`` 出图，
    按住它就等于这一段不再画任何像素；相机、包围盒与裁剪范围的计算不受影响。
    只换实例属性：还原时把实例属性删掉，类上的原方法自然恢复；实例上本来就有覆盖
    （测试替身、验收脚本的取证包装）时原样放回。
    """
    if plotter is None:
        yield
        return
    try:
        original = plotter.__dict__.get("render", _RENDER_ATTRIBUTE_MISSING)
        plotter.render = _skip_plotter_render
    except Exception:
        # 拿不到实例字典或不允许赋值（例如带 __slots__ 的替身）：照常渲染，不拦住宿主。
        yield
        return
    try:
        yield
    finally:
        try:
            if original is _RENDER_ATTRIBUTE_MISSING:
                plotter.__dict__.pop("render", None)
            else:
                plotter.render = original
        except Exception:
            pass


class QuickCloseMessageBox(QMessageBox):
    def showEvent(self, event):
        super().showEvent(event)
        self._install_right_click_filters()

    def _install_right_click_filters(self):
        self.installEventFilter(self)
        for child in self.findChildren(QWidget):
            child.installEventFilter(self)

    def eventFilter(self, watched, event):
        if event.type() == QEvent.MouseButtonPress and event.button() == Qt.RightButton:
            self.reject()
            return True
        return super().eventFilter(watched, event)


def _cjk_font_file():
    """系统里能画中文 / 希腊字母的 TrueType 字体；都找不到时返回 None（回退默认字体）。"""
    fonts_dir = os.path.join(os.environ.get("SystemRoot", r"C:\Windows"), "Fonts")
    for name in ("msyh.ttc", "simhei.ttf", "msyhbd.ttc", "simsun.ttc"):
        path = os.path.join(fonts_dir, name)
        if os.path.isfile(path):
            return path
    return None


def _world_to_display(renderer, point):
    """世界坐标 -> 渲染窗口显示坐标（原点左下）。"""
    renderer.SetWorldPoint(float(point[0]), float(point[1]), float(point[2]), 1.0)
    renderer.WorldToDisplay()
    return renderer.GetDisplayPoint()


def _point_segment_distance(px, py, ax, ay, bx, by):
    """显示平面上点到线段的距离。"""
    dx, dy = bx - ax, by - ay
    length_sq = dx * dx + dy * dy
    if length_sq <= 1e-12:
        return float(np.hypot(px - ax, py - ay))
    t = max(0.0, min(1.0, ((px - ax) * dx + (py - ay) * dy) / length_sq))
    return float(np.hypot(px - (ax + t * dx), py - (ay + t * dy)))


def _ray_aabb_entry(origin, direction, bounds):
    """射线与轴对齐包围盒的进入参数 t（0~1 之间）；不相交返回 None。"""
    t_min, t_max = 0.0, 1.0
    for axis in range(3):
        low, high = float(bounds[2 * axis]), float(bounds[2 * axis + 1])
        o, d = float(origin[axis]), float(direction[axis])
        if abs(d) < 1e-12:
            if o < low or o > high:
                return None
            continue
        t1, t2 = (low - o) / d, (high - o) / d
        if t1 > t2:
            t1, t2 = t2, t1
        t_min = max(t_min, t1)
        t_max = min(t_max, t2)
        if t_min > t_max:
            return None
    return t_min


class My3DAnalyzer(TimeIntervalMixin, SourceWorkspaceMixin, BlenderRecipeMixin, ViewRecipeMixin, EnhancementInteractionMixin, EdcIntegrationMixin, CropInteractionMixin, SliceLocatorMixin, ViewSurfacesMixin, QWidget):
    refreshFinished = pyqtSignal(object)
    refreshFailed = pyqtSignal(object, str)

    COMPARABLE_1D_PAGE_KINDS = {"slice_dos", "energy_dos", "edc_curve"}
    COMPARISON_PAGE_KIND = "curve_comparison_1d"
    LOG_1D_PAGE_KIND = "log_curve"
    #: 插件分析结果页：数据完全来自结果快照，不重算、不参与体积后台计算。
    PLUGIN_CURVE_PAGE_KIND = "plugin_curve"
    #: 插件曲线组结果页：共用一条横坐标，每条曲线自己的标签。
    PLUGIN_CURVES_PAGE_KIND = CURVES_PAGE_KIND
    #: 插件二维结果页：自己的两条坐标轴、轴名与物理量（色条标题）。
    PLUGIN_MAP_PAGE_KIND = MAP_PAGE_KIND
    #: 插件派生结果页（API 3）：冻结来源 + 插件同步计算，宿主负责绘图与导出。
    PLUGIN_DERIVED_PAGE_KIND = DERIVED_PAGE_KIND
    PATH_SLICE_PAGE_KIND = "path_slice"
    GLOBAL_DENOISE_PAGE_ID = "__global_denoise__"
    SCOPE_DENOISE_PAGE_PREFIX = "__scope_denoise__:"
    DENOISE_CONTROL_STATE_KEYS = (
        "gaussian",
        "median",
        "sg",
        "wavelet",
        "nlmeans",
        "low_rank",
    )
    FULL_SCOPE_ID = "full"
    ROTATION_CACHE_LIMIT = 4
    #: 持有焦点时方向键留给文本编辑，不用于逐帧。
    EDITABLE_CLASS_MARKERS = ("LineEdit", "EditBox", "SpinBox", "TextEdit", "PlainTextEdit")
    #: 持有焦点时方向键归这些控件自己用（滑条 / 下拉框 / 页面树）。
    NAVIGATION_CLASS_MARKERS = ("Slider", "Combo", "Tree")
    #: 右键菜单统一走 theme.context_menu_qss()（抬升面 + 圆角 + 禁用态 + 分隔线）。
    CONTEXT_MENU_STYLE = theme.context_menu_qss()
    BUILTIN_PAGE_CREATE_ACTIONS = (
        ("builtin:energy_dos", "能级态密度", 10.0),
        ("builtin:second_derivative", "二阶导", 40.0),
    )
    CROP_BOX_HANDLE_GRAB_RADIUS = 10.0

    def __init__(self):
        super().__init__()
        self.settings = QSettings("ARPES", "ARPES_3dMAP")
        theme.initialize_theme(self.settings.value("ui/theme", "light", type=str))
        theme.apply_app_font()
        theme.apply_siui_palette()  # 必须先于任何 SiUI 控件创建
        self.setWindowOpacity(0)

        self.core = AnalyzerCore()
        self.base_raw_data = None
        self.base_coords = None
        self.original_raw_data = None
        self.original_coords = None
        self.clip_ranges = None
        self.home_slice_info = None
        self.precise_logical_bounds = None
        self.last_synced_slice_texts = None
        self.active_page_spec = None
        self.last_visual_page_id = None
        self.global_denoise_methods = []
        self.shared_denoised_raw_data = None
        self.shared_denoise_signature = self._denoise_signature([])
        self.shared_denoise_version = 0
        self.data_scopes = {}
        self._scope_generation = 0
        self._scope_data_cache = ArrayLRUCache()
        self._local_crop_denoise_cache = ArrayLRUCache()
        self._scope_committed_signatures = {}
        self._pending_denoise_methods = None
        self._pending_denoise_signature = None
        self._pending_denoise_scope_id = None
        self._pending_scope_denoise_keys = set()
        self._pending_roi_scope_id = None
        self._syncing_controls = False
        # 积分区间的唯一真值：控件、页面参数与计算都从这里派生。
        self.axis_space = None
        self.axis_interval = None
        self.axis_interval_controller = AxisIntervalController(self)
        self.time_space = None
        self.time_interval = None
        self.time_interval_controller = AxisIntervalController(self)
        self.loaded_npz_stem = "data"
        self._preserve_control_tab_on_next_page_sync = False
        self.curve_clipboard = None
        self._orig_volume_opacity = None
        self._box_interacting = False
        self._box_bounds_signature = None
        self._canvas_layout_pending = False
        self.rotation_angle = 0.0
        self._rendered_rotation_angle = 0.0
        self._actor_preview_rotation_angle = None
        self._rotation_cache = {}
        self._computed_volume_cache = ArrayLRUCache()
        self._axis_prefix_cache = None
        self._second_derivative_volume_cache = None
        self._render_exact_ready = True
        self._last_compute_backend = "CPU"
        self._last_ui_transfer_signature = None
        self._saved_3d_camera_position = None
        self._camera_e_flip_applied = False
        self._camera_observer_id = None
        self._camera_interaction_observer_id = None
        self._camera_view_sync_timer = None

        self.settings_dialog = None
        self.render_quality = resolved_render_quality(
            self.settings.value("rendering/quality", new_render_quality())
        )
        saved_backend = self.settings.value("compute_backend", "Auto", type=str)
        self.backend_manager = BackendManager(saved_backend)
        self._sync_gpu_display_backend()
        self.refresh_coordinator = RefreshCoordinator(self)
        self.refresh_coordinator.dispatch_requested.connect(self._dispatch_refresh_request)
        self.refresh_coordinator.result_ready.connect(self._on_refresh_result)
        self.refresh_coordinator.failed.connect(self._on_refresh_failed)
        self.refresh_coordinator.status_changed.connect(self._on_refresh_status_changed)
        # 多数据源会话管理器：先于任何加载/页面构造就绪，切换器在工具栏里创建。
        self._init_source_workspaces()

        self.current_render_context = None
        self.axis_crop_selector = None
        self.axis_crop_selectors = {}
        self._crop_box_widget = None
        self._crop_box_widgets = {}
        self._crop_box_widget_ids = {}
        self._crop_box_signatures = {}
        self._crop_box_label_actors = {}
        self._crop_box_syncing_ids = set()
        self.axis_crop_overlay = None
        self.axis_crop_canvas_cid = None
        # 轴标题是会话内状态：关页清该页、换数据整体清空。
        self.axis_title_state = AxisTitleState()
        self.axis_title_controller = None

        if "TOOL_TIP" not in SiGlobal.siui.windows:
            SiGlobal.siui.windows["TOOL_TIP"] = ToolTipWindow()
            SiGlobal.siui.windows["TOOL_TIP"].show()
            SiGlobal.siui.windows["TOOL_TIP"].setOpacity(0)
        self._apply_feedback_styles()

        self.setWindowTitle(f"{APP_NAME} v{APP_VERSION}")
        self.resize(1550, 950)
        self.setObjectName("MainWindow")
        self.setStyleSheet(
            f"QWidget#MainWindow {{ background-color: {theme.BG_0}; }}"
            f"QLabel {{ color: {theme.TEXT_1}; background: transparent; }}"
        )

        self.init_ui()
        self._init_slice_locator()
        theme.changed.connect(self._on_theme_changed)
        self.crop_controller = CropController(self)
        self.selection_controller = SelectionBoxController(self)
        self.toast_manager = ToastManager(self)
        # 体渲染会话与相机观察者都挂在各自的渲染面上，由 _create_view_surfaces 负责。
        self.path_slice_controller = PathSliceController(self)
        self._init_enhancement()
        # 相机交互期间按约 30 Hz 回读姿态（拖动/滚轮/平移中的输入框跟随），
        # 交互结束由 EndInteractionEvent 再做一次精确回读并停表。
        self._camera_view_sync_timer = QTimer(self)
        self._camera_view_sync_timer.setInterval(33)
        self._camera_view_sync_timer.timeout.connect(self._tick_camera_view_sync)
        # 扩展在 Qt 与宿主接口就绪之后才加载；未安装任何扩展时这里什么都不做，
        # 主程序的行为与之前完全一致。整段兜底：扩展出任何问题都不能让主程序
        # 打不开——没有扩展时功能照旧，有扩展时最差也只是效果没应用。
        self.plugin_session = None
        try:
            session = PluginSession(self)
            session.startup()
            session.mount_cards(self.page_render)
            session.mount_analysis_cards(self.page_render)
            self.plugin_session = session
        except Exception as exc:
            print(f"Extension startup failed: {type(exc).__name__}: {exc}")
            traceback.print_exc()
        # 提示要等窗口显示之后再弹，构造期 Toast 还没有可用的落点。
        QTimer.singleShot(0, self._notify_plugin_load_issues)
        self._update_render_status("complete", self.backend_manager.selected_backend_name())
        self.bind_all_events()
        self._initialize_result_workspace()
        self._install_page_keyboard_shortcuts()
        self.initial_control_state = self._capture_control_state()
        self._update_export_button_states()
        self.update_controller = UpdateController(self, self.settings)
        QTimer.singleShot(5000, self.update_controller.check_automatically)

    def _apply_feedback_styles(self):
        tooltip_window = SiGlobal.siui.windows.get("TOOL_TIP")
        if tooltip_window is None:
            return

        tooltip_window.bg_label.setColor(theme.BG_2)
        tooltip_window.text_label.setStyleSheet(f"color: {theme.TEXT_1}; padding: 8px;")
        tooltip_window.highlight_mask.setFixedStyleSheet("border-radius: 6px")

    def showEvent(self, event):
        super().showEvent(event)
        if not hasattr(self, "_initialized_layout"):
            QTimer.singleShot(50, self.run_brute_force_layout)
            self._initialized_layout = True

    def run_brute_force_layout(self):
        self.showMaximized()
        self.showNormal()
        self.showMaximized()
        self.page_container.setCurrentIndex(0)
        self.updateGeometry()
        self.setWindowOpacity(1)
        self.activateWindow()
        self.raise_()

    def _install_page_keyboard_shortcuts(self):
        app = QApplication.instance()
        if app is not None:
            app.installEventFilter(self)
            install_numeric_wheel_filter(app)
        self._install_global_shortcuts()

    def _install_global_shortcuts(self):
        """Ctrl 系全局快捷键（窗口级，文本框焦点下 Ctrl+字母不冲突）。"""
        def _bind(key, handler):
            shortcut = QShortcut(QKeySequence(key), self)
            shortcut.setContext(Qt.WindowShortcut)
            shortcut.activated.connect(handler)
            return shortcut

        self._global_shortcuts = [
            _bind("Ctrl+O", self.on_load),
            _bind("Ctrl+S", self.open_publication_dialog),
            _bind("Ctrl+1", lambda: self._select_control_page(0)),
            _bind("Ctrl+W", self.left_workspace.close_current_page),
        ]

    def _focus_blocks_frame_step(self, focus_widget=None):
        """文本编辑、其它滑条、下拉框、页面树持有焦点时，方向键不用于逐帧。

        ``focus_widget`` 只给测试注入用；缺省看真实焦点。
        """
        if focus_widget is None:
            focus_widget = QApplication.focusWidget()
        interval_control = getattr(self.timeline_bar, "time_interval_control", None)
        range_slider = getattr(interval_control, "range_slider", None)
        if (
            focus_widget is None
            or focus_widget is self.timeline_bar.slider_time
            or (range_slider is not None and focus_widget is range_slider)
        ):
            return False
        if self._widget_has_class_marker(focus_widget, self.EDITABLE_CLASS_MARKERS):
            return True
        return self._widget_has_class_marker(focus_widget, self.NAVIGATION_CLASS_MARKERS)

    def _handle_frame_step_shortcut(self, event):
        """←/→ 逐帧移动时间轴，Shift+←/→ 步进 10 帧（允许按住连发）。"""
        if event.modifiers() not in (Qt.NoModifier, Qt.KeypadModifier, Qt.ShiftModifier):
            return False
        if event.key() not in (Qt.Key_Left, Qt.Key_Right):
            return False
        if self._focus_blocks_frame_step():
            return False

        slider = self.timeline_bar.slider_time
        if hasattr(slider, "isEnabled") and not slider.isEnabled():
            return False
        if slider.maximum() <= slider.minimum():
            return False
        step = 10 if event.modifiers() & Qt.ShiftModifier else 1
        delta = step if event.key() == Qt.Key_Right else -step
        value = max(slider.minimum(), min(slider.maximum(), slider.value() + delta))
        if value == slider.value():
            return True
        slider.setValue(value)
        return True

    def eventFilter(self, watched, event):
        try:
            return self._filter_event(watched, event)
        except Exception as exc:
            # 应用级过滤器里的未捕获异常会被 PyQt5 转成 qFatal 中止进程：
            # 只记一行，事件按「不处理」返回。
            print(f"Window event filter failed: {type(exc).__name__}: {exc}")
            return False

    def _filter_event(self, watched, event):
        event_type = event.type()
        if event_type == QEvent.Resize:
            if watched is getattr(self, "left_display_stack", None):
                self._position_canvas_tool_overlay()
                return False
            for surfaces in (self.__dict__.get("_view_surfaces") or {}).values():
                if surfaces is not None and watched is surfaces.stack:
                    self._position_view_surfaces_overlay(surfaces)
                    return False
        if event_type not in (
            QEvent.KeyPress, QEvent.WindowDeactivate, QEvent.FocusOut,
            QEvent.Enter, QEvent.MouseMove, QEvent.MouseButtonPress,
            QEvent.MouseButtonRelease, QEvent.ContextMenu,
        ):
            return False
        # 应用级过滤器会看到所有窗口的事件：只处理主窗口自己的控件，
        # 呼出窗口（对话框、工具浮窗）里的按键与点击不能被宿主抢走。
        if not self._is_own_window_event(watched):
            return False
        path_controller = self._path_slices()
        if event_type == QEvent.KeyPress and path_controller is not None and path_controller.handle_key_event(event):
            return True
        if event_type == QEvent.KeyPress and self._enhancement_event_filter(watched, event):
            return True
        if event_type in (
            QEvent.KeyPress, QEvent.Enter, QEvent.MouseMove, QEvent.MouseButtonPress,
            QEvent.MouseButtonRelease, QEvent.ContextMenu,
        ):
            try:
                if self._crop_event_filter(watched, event):
                    return True
            except Exception as exc:
                # 应用级过滤器里的未捕获异常会被 PyQt5 转成 qFatal 中止进程：
                # 工具交互失败只记一行，不能让整个程序退出。
                print(f"Crop event filter failed: {type(exc).__name__}: {exc}")
        if event_type in (QEvent.WindowDeactivate, QEvent.FocusOut):
            # 失焦时结束标题拖动，避免松手事件永远收不到。
            if self._axis_title_dragging():
                self._reset_axis_title_interaction()
        if event_type == QEvent.KeyPress:
            if not self._page_keyboard_shortcuts_enabled():
                return False
            if self._handle_curve_clipboard_shortcut(event):
                return True
            if self._handle_number_page_shortcut(event):
                return True
            if self._handle_frame_step_shortcut(event):
                return True
        return False

    def _page_keyboard_shortcuts_enabled(self):
        return (
            self.isVisible()
            and QApplication.activeWindow() is self
            and QApplication.activeModalWidget() is None
        )

    def _is_own_window_event(self, watched):
        """事件是否来自主窗口自己的控件：对话框与工具浮窗里的事件不算。"""
        if not isinstance(watched, QWidget):
            return False
        try:
            host = self.window()
        except RuntimeError:
            # 用 __new__ 造的替身没有 QWidget 部分：按宿主就是自己判断。
            host = self
        try:
            return watched.window() is host
        except Exception:
            # 控件的 Python 属性可能遮蔽 window()（例如把宿主窗口存成 self.window）：
            # 这类事件按「不属于主窗口」处理，不能从这里抛出去。
            return False

    @staticmethod
    def _number_shortcut_index(event):
        key_to_index = {
            Qt.Key_1: 0,
            Qt.Key_2: 1,
            Qt.Key_3: 2,
            Qt.Key_4: 3,
        }
        return key_to_index.get(event.key())

    @staticmethod
    def _widget_has_class_marker(widget, markers) -> bool:
        """按基类名判断控件种类；Qt 没有稳定的类型查询，类名链够用且不依赖导入。"""
        if widget is None:
            return False
        current_class = widget.__class__
        while current_class is not object:
            name = current_class.__name__
            if any(marker in name for marker in markers):
                return True
            current_class = current_class.__base__
        return False

    def _focus_accepts_number_input(self):
        focus_widget = QApplication.focusWidget()
        if self._widget_has_class_marker(
                focus_widget, self.EDITABLE_CLASS_MARKERS):
            return True
        # 可编辑下拉框把焦点留在组合框本身，文字由内部编辑框接收；此时数字
        # 应输入到框内，而不是触发 1-4 数字切页。
        if self._widget_has_class_marker(focus_widget, ("ComboBox",)):
            is_editable = getattr(focus_widget, "isEditable", None)
            return bool(is_editable()) if callable(is_editable) else False
        return False

    @staticmethod
    def _widget_is_descendant(widget, ancestor):
        current = widget
        while current is not None:
            if current is ancestor:
                return True
            current = current.parentWidget()
        return False

    def _curve_clipboard_shortcuts_target_left_workspace(self):
        if self._focus_accepts_number_input():
            return False

        focus_widget = QApplication.focusWidget()
        if focus_widget is not None:
            if self._widget_is_descendant(focus_widget, self.left_workspace):
                return True
            if self._widget_is_descendant(focus_widget, self.left_display_stack):
                return True

        return self._cursor_inside_widget(self.left_workspace, QCursor.pos())

    def _handle_curve_clipboard_shortcut(self, event):
        if event.isAutoRepeat() or event.modifiers() != Qt.ControlModifier:
            return False
        if event.key() not in (Qt.Key_C, Qt.Key_V):
            return False
        if not self._curve_clipboard_shortcuts_target_left_workspace():
            return False

        if event.key() == Qt.Key_C:
            self._copy_current_curve_to_clipboard(show_message=True)
        else:
            self._paste_curve_to_comparison_page(show_message=True)
        return True

    def _handle_number_page_shortcut(self, event):
        if event.isAutoRepeat() or event.modifiers() not in (Qt.NoModifier, Qt.KeypadModifier):
            return False

        index = self._number_shortcut_index(event)
        if index is None or self._focus_accepts_number_input():
            return False

        return self._select_page_under_cursor(index)

    @staticmethod
    def _cursor_inside_widget(widget, global_pos):
        if widget is None or not widget.isVisible():
            return False

        if not widget.rect().contains(widget.mapFromGlobal(global_pos)):
            return False

        hovered = QApplication.widgetAt(global_pos)
        if hovered is None:
            return True

        current = hovered
        while current is not None:
            if current is widget:
                return True
            current = current.parentWidget()
        return False

    def _select_page_under_cursor(self, index):
        cursor_pos = QCursor.pos()
        if self._cursor_inside_widget(self.left_workspace, cursor_pos):
            self._select_left_workspace_page_by_index(index)
            return True
        return False

    def _ordered_left_workspace_page_ids(self):
        # 数字切页按页面树中当前可见行的顺序走。
        return self.left_workspace.visible_page_ids()

    def _select_left_workspace_page_by_index(self, index):
        page_ids = self._ordered_left_workspace_page_ids()
        if 0 <= index < len(page_ids):
            self._activate_left_workspace_page_from_shortcut(page_ids[index])
            return True
        return False

    def _activate_left_workspace_page_from_shortcut(self, page_id):
        self._preserve_control_tab_on_next_page_sync = True
        try:
            self.left_workspace.activate_page(page_id)
        finally:
            self._preserve_control_tab_on_next_page_sync = False

    def init_ui(self):
        outer_layout = QVBoxLayout(self)
        outer_layout.setContentsMargins(0, 0, 0, 0)
        outer_layout.setSpacing(0)

        self._build_toolbar()
        outer_layout.addWidget(self.toolbar)

        # 渲染面按视图创建：启动时先建一套（首个视图直接接管它），之后每个视图一套。
        self._init_view_surfaces_state()
        self._create_view_surfaces(None)
        self._activate_view_surfaces(None)

        # 空白控制页是会话级状态（去噪细节等），全局一份，跟着活动视图换栈。
        self.page_control_blank = BlankControlPage(self.left_display_stack)
        self.left_display_stack.addWidget(self.page_control_blank)
        self._position_canvas_tool_overlay()

        self.left_workspace = ResultWorkspace(
            self.left_display_stack,
            self,
            surface_factory=self._surfaces_for_view,
            surface_destroyer=self._destroy_view_surfaces,
            surface_activator=self._activate_view_surfaces,
        )

        self.right_panel = QFrame()
        self.right_panel.setObjectName("control_panel")
        self.right_panel.setMinimumWidth(328)
        self.right_panel.setStyleSheet(f"QFrame#control_panel {{ background-color: {theme.BG_2}; border: none; border-left: 1px solid {theme.BORDER_HEX}; }}")
        right_vbox = QVBoxLayout(self.right_panel)
        right_vbox.setContentsMargins(16, 8, 16, 8)
        right_vbox.setSpacing(0)

        self.page_container = QStackedWidget()
        self.page_render = RenderControlPage()
        self.page_container.addWidget(self.page_render)

        right_vbox.addWidget(self.page_container)

        # 底条只排布位置和时间区间；画布视图控件由悬浮工具栏持有，
        # 既有调用方仍通过 timeline_bar 的同名入口读写状态。
        self.timeline_bar = TimelineBar(
            self.left_workspace, view_controls=self.canvas_tool_overlay
        )
        self.left_workspace.set_footer_widget(self.timeline_bar)
        # 启动时还没有数据：两个区间组都隐藏，底栏不占画布高度。
        self.timeline_bar.set_timeline_visible(False, animate=False)

        self.main_splitter = QSplitter(Qt.Horizontal)
        self.main_splitter.setChildrenCollapsible(False)
        self.main_splitter.addWidget(self.left_workspace)
        self.main_splitter.addWidget(self.right_panel)
        self.main_splitter.setHandleWidth(1)
        self.main_splitter.setStyleSheet(
            f"QSplitter::handle {{ background: {theme.BG_0}; }}"
            f"QSplitter::handle:hover {{ background: {theme.BORDER_HEX}; }}"
        )
        self.main_splitter.setStretchFactor(0, 1)
        self.main_splitter.setStretchFactor(1, 0)
        self.main_splitter.setSizes([1100, 328])
        saved_sizes = self.settings.value("main_splitter_sizes")
        if saved_sizes:
            try:
                sizes = [max(200, int(x)) for x in saved_sizes]
                if len(sizes) == 2:
                    panel_width = min(420, max(328, sizes[1]))
                    self.main_splitter.setSizes([sum(sizes) - panel_width, panel_width])
            except (TypeError, ValueError):
                pass
        self.main_splitter.splitterMoved.connect(self._save_splitter_sizes)
        outer_layout.addWidget(self.main_splitter, 1)

        self._build_statusbar()
        outer_layout.addWidget(self.statusbar)

        # 双端区间条、长度输入和锁定灯共享页面自己的 AxisInterval。
        self.axis_interval_controller.attach(
            interval_widget=self.timeline_bar.interval_control,
            box_length=self.timeline_bar.interval_control.input_length,
            label_lock=self.status_lock,
        )
        self.time_interval_controller.attach(
            interval_widget=self.timeline_bar.time_interval_control,
            box_length=self.timeline_bar.time_interval_control.input_length,
        )
        # 加载数据前没有任何页面持有区间：控件先落下禁用态。
        self.axis_interval_controller.clear()
        self.time_interval_controller.clear()

        # 视图网格的宿主胶水：点选激活、拖入建视图、快照与失效标记。
        self.view_controller = ViewWorkspaceController(self, self.left_workspace)

    def _save_splitter_sizes(self, *_args):
        sizes = getattr(self, "main_splitter", None)
        if sizes is not None:
            self.settings.setValue("main_splitter_sizes", self.main_splitter.sizes())

    def _build_toolbar(self):
        self.toolbar = QFrame(self)
        self.toolbar.setObjectName("top_toolbar")
        self.toolbar.setFixedHeight(60)
        self.toolbar.setStyleSheet(
            f"QFrame#top_toolbar {{ background-color: {theme.BG_2};"
            f"border: none; border-bottom: 1px solid {theme.BORDER_HEX}; }}"
        )
        row = QHBoxLayout(self.toolbar)
        row.setContentsMargins(18, 8, 18, 8)
        row.setSpacing(10)

        badge = QLabel("B", self.toolbar)
        badge.setAlignment(Qt.AlignCenter)
        badge.setFixedSize(32, 32)
        badge.setStyleSheet(
            f"background: {theme.ACCENT}; color: {theme.ACCENT_ON};"
            "border-radius: 8px; font-size: 18px; font-weight: 700;"
        )
        row.addWidget(badge)
        brand = QVBoxLayout()
        brand.setSpacing(0)
        title = QLabel(APP_NAME, self.toolbar)
        title.setStyleSheet(f"color: {theme.TEXT_1}; background: transparent; font-size: 16px; font-weight: 600;")
        caption = QLabel("ANALYSIS WORKSPACE", self.toolbar)
        caption.setStyleSheet(f"color: {theme.TEXT_3}; background: transparent; font-size: 8px;")
        brand.addWidget(title)
        brand.addWidget(caption)
        row.addLayout(brand)
        row.addSpacing(8)

        def separator():
            line = QFrame(self.toolbar)
            line.setFixedSize(1, 22)
            line.setStyleSheet(f"background: {theme.BORDER_HEX};")
            return line

        def _make_tb_btn(text, kind, width=92, *, raised=False):
            btn = ActionButton(self.toolbar)
            btn.setFixedHeight(32)
            btn.setFixedWidth(width)
            btn.attachment().setText(text)
            btn.setProperty("raisedButton", raised)
            theme.style_push_button(btn, kind)
            icon_names = {
                "打开数据": "ic_fluent_folder_open_regular",
                "截图样式": "ic_fluent_camera_regular",
                "Blender": "ic_fluent_cube_regular",
                "导出": "ic_fluent_arrow_export_regular",
            }
            if text in icon_names:
                theme.set_button_icon(btn, icon_names[text], 16, on_accent=kind == "primary")
                btn.setIconSize(QSize(16, 16))
            return btn

        row.addWidget(separator())
        self.btn_tb_load = _make_tb_btn("打开数据", "quiet", 96)
        self.btn_tb_load.setToolTip("打开数据 (Ctrl+O)")
        row.addWidget(self.btn_tb_load)
        row.addWidget(separator())
        self.single_source_badge = QLabel("数据源", self.toolbar)
        self.single_source_badge.setFixedSize(180, 36)
        self.single_source_badge.setAlignment(Qt.AlignCenter)
        self.single_source_badge.setStyleSheet(
            f"color: {theme.TEXT_2}; background: transparent; border: none; font-size: 11px;"
        )
        self.single_source_badge.hide()
        row.addWidget(self.single_source_badge)
        self.source_switcher_bar = SourceSwitcherBar(self.toolbar)
        self.source_switcher_bar.source_selected.connect(self.activate_source)
        self.source_switcher_bar.alias_committed.connect(self._commit_source_alias)
        self._sync_source_switcher()
        row.addWidget(self.source_switcher_bar)
        row.addStretch(1)

        self.theme_switch = DayNightSwitch(self.toolbar)
        self.theme_switch.setObjectName("theme_switch")
        self.theme_switch.set_theme(theme.current_theme(), animate=False)
        self.theme_switch.theme_requested.connect(self._set_theme)
        row.addWidget(self.theme_switch)
        self.btn_agent = _make_tb_btn("Agent", "quiet", 74)
        self.btn_agent.setToolTip("Agent 对话与本机 MCP 连接")
        self.btn_agent.clicked.connect(self.open_agent)
        row.addWidget(self.btn_agent)

        self.btn_tb_shot = _make_tb_btn("截图样式", "secondary", 92)
        self.btn_tb_shot.setToolTip("选择截图样式并预览导出（仅影响截图，不改变左侧视图）")
        self.btn_tb_shot.hide()
        self._update_screenshot_tooltip()
        self.btn_tb_blender = _make_tb_btn("Blender", "quiet", 82)
        self.btn_tb_blender.setToolTip("多页面导出 Blender 工程，或打开已有工程调整显示并原位更新资产")
        row.addWidget(self.btn_tb_blender)
        self.btn_main_export = _make_tb_btn("导出", "primary", 74, raised=True)
        self.btn_main_export.setToolTip("冻结当前视图，设置并导出版图")
        row.addWidget(self.btn_main_export)

        self.btn_tb_settings = ActionButton(self.toolbar)
        self.btn_tb_settings.setProperty("compactIconButton", True)
        self.btn_tb_settings.setProperty("raisedButton", True)
        self.btn_tb_settings.setFixedSize(28, 26)
        self.btn_tb_settings.setAccessibleName("设置")
        self.btn_tb_settings.setToolTip("设置")
        theme.style_push_button(self.btn_tb_settings, "quiet")
        theme.set_button_icon(self.btn_tb_settings, "ic_fluent_settings_regular", 18)
        self.btn_tb_settings.setIconSize(QSize(18, 18))
        self.btn_tb_settings.clicked.connect(self.open_settings)
        row.addWidget(self.btn_tb_settings)

        self.btn_tb_load.clicked.connect(self.on_load)
        self.btn_tb_shot.clicked.connect(self.open_publication_dialog)
        self.btn_tb_blender.clicked.connect(lambda: self.open_blender_project_dialog())
        self.btn_main_export.clicked.connect(self.open_publication_dialog)

    def _set_theme(self, name):
        self.settings.setValue("ui/theme", name)
        theme.set_theme(name)

    def _on_theme_changed(self, name):
        self.theme_switch.set_theme(name)
        self.CONTEXT_MENU_STYLE = theme.context_menu_qss()
        self._apply_feedback_styles()
        self.left_display_stack.setStyleSheet(display_stack_qss())
        self.plotter.set_background(theme.CANVAS_BG)
        self.volume_session.update_theme()
        context = self.current_render_context
        view = context.get("view") if isinstance(context, dict) else None
        if view == "1d_comparison":
            line_colors = [
                theme.CURVE_PALETTE[index % len(theme.CURVE_PALETTE)]
                for index in range(len(self.ax_2d.lines))
            ]
        elif view in {"1d", "waterfall"}:
            line_colors = [theme.ACCENT] * len(self.ax_2d.lines)
        else:
            line_colors = None
        crop_selectors = list((getattr(self, "axis_crop_selectors", None) or {}).values())
        if self.axis_crop_selector is not None and self.axis_crop_selector not in crop_selectors:
            crop_selectors.append(self.axis_crop_selector)
        for selector in (*crop_selectors, getattr(self, "_enhancement_selector", None)):
            if selector is not None:
                selector.update_theme()
        VisualEngine.apply_2d_theme(
            self.ax_2d,
            self.canvas_2d,
            line_colors=line_colors,
            colorbars=getattr(self, "_enhancement_colorbars", None) or (),
        )
        self.plotter.render()
        path_controller = self._path_slices()
        if path_controller is not None:
            path_controller.on_theme_changed()
        # 非活动渲染面在这里按新主题重绘（不重算数据）；活动那一套上面已处理。
        self._apply_theme_to_surfaces()

    def _build_statusbar(self):
        """底部状态栏：运行状态 / 当前页 / 光标坐标 / 数据与后端信息。"""
        self.statusbar = QFrame(self)
        self.statusbar.setObjectName("status_bar")
        self.statusbar.setFixedHeight(28)
        self.statusbar.setStyleSheet(
            f"QFrame#status_bar {{ background-color: {theme.BG_2};"
            f"border: none; border-top: 1px solid {theme.BORDER_HEX}; }}"
        )
        row = QHBoxLayout(self.statusbar)
        row.setContentsMargins(14, 0, 14, 0)
        row.setSpacing(20)

        base_qss = f"color: {theme.TEXT_2}; font-size: 10px; background: transparent;"

        self.status_state = QLabel("● 就绪", self.statusbar)
        self.status_state.setStyleSheet(f"color: {theme.SUCCESS}; font-size: 10px; background: transparent;")
        # 区间锁定指示：跟在运行状态灯旁边，绿=已锁定、灰=未锁定。
        self.status_lock = QLabel("● 区间未锁定", self.statusbar)
        self.status_lock.setStyleSheet(
            f"color: {theme.TEXT_3}; font-size: 10px; background: transparent;"
        )
        self.status_page = QLabel("未加载数据", self.statusbar)
        self.status_page.setStyleSheet(base_qss)
        self.status_cursor = QLabel("", self.statusbar)
        self.status_cursor.setStyleSheet(base_qss + f"font-family: {theme.FONT_MONO};")
        self.status_info = QLabel("", self.statusbar)
        self.status_info.setStyleSheet(base_qss + f"font-family: {theme.FONT_MONO};")
        self.status_version = QLabel(f"v{APP_VERSION}", self.statusbar)
        self.status_version.setFixedHeight(20)
        self.status_version.setStyleSheet(base_qss + f"font-family: {theme.FONT_MONO}; border: none;")

        row.addWidget(self.status_state)
        row.addWidget(self.status_lock)
        row.addWidget(self.status_page)
        row.addWidget(self.status_cursor)
        row.addStretch(1)
        row.addWidget(self.status_info)
        row.addSpacing(8)
        row.addWidget(self.status_version)

        self._last_cursor_status_ts = 0.0
        self.canvas_2d.mpl_connect("motion_notify_event", self._on_status_cursor_motion)

    def _on_status_cursor_motion(self, event):
        """2D 画布光标坐标上报（100ms 节流，仅 2D 页可见时）。"""
        import time as _time

        now = _time.monotonic()
        if now - self._last_cursor_status_ts < 0.1:
            return
        self._last_cursor_status_ts = now
        if self.left_display_stack.currentWidget() is not self.canvas_2d:
            return
        if event.xdata is None or event.ydata is None:
            self.status_cursor.setText("")
            return
        self.status_cursor.setText(f"光标: x={event.xdata:.3f}, y={event.ydata:.3f}")

    def _update_statusbar(self):
        """同步状态栏：运行状态、当前页、数据形状与计算后端。"""
        state_label = getattr(self, "status_state", None)
        if state_label is None:
            return

        spec = self.left_workspace.current_spec() if hasattr(self, "left_workspace") else None
        if spec is not None:
            self.status_page.setText(str(spec.title))
        elif self.core.raw_data is None:
            self.status_page.setText("未加载数据")

        parts = []
        manager = self.__dict__.get("source_manager")
        active_source = manager.active() if manager is not None else None
        if active_source is not None and active_source.alias:
            parts.append(f"数据源: {active_source.alias}")
        if self.core.raw_data is not None:
            parts.append("×".join(str(d) for d in self.core.raw_data.shape))
        backend = getattr(self, "_last_compute_backend", "") or ""
        if backend:
            parts.append(f"{backend}计算")
        self.status_info.setText(" · ".join(parts))
        page_tree = getattr(getattr(self, "left_workspace", None), "page_tree", None)
        if page_tree is not None:
            if self.core.raw_data is None:
                page_tree.clear_source_summary()
            else:
                filename = os.path.basename(str(getattr(active_source, "primary_path", "") or ""))
                assignment = getattr(self.__dict__.get("core"), "axis_assignment", None)
                page_tree.set_source_summary(
                    getattr(active_source, "alias", "当前数据源"),
                    filename or "实验数据",
                    self.core.raw_data.shape,
                    backend,
                    assignment_summary=assignment.summary() if assignment is not None else "",
                    needs_confirmation=bool(assignment.needs_confirmation) if assignment is not None else False,
                    warnings=assignment.warnings if assignment is not None else (),
                )

    def _on_canvas_layout_changed(self):
        """底条呼出/收起/换行后合并刷新画布几何，不在动画每一帧反复重建。"""
        if self.__dict__.get("_canvas_layout_pending"):
            return
        self._canvas_layout_pending = True
        QTimer.singleShot(0, self._flush_canvas_layout_refresh)

    def _flush_canvas_layout_refresh(self):
        self._canvas_layout_pending = False
        self._position_canvas_tool_overlay()
        stack = getattr(self, "left_display_stack", None)
        plotter = getattr(self, "plotter", None)
        if (
            stack is None
            or plotter is None
            or self.core.raw_data is None
            or stack.currentWidget() is not plotter
        ):
            return
        try:
            plotter.render()
        except Exception:
            # 动画只改布局与绘制，渲染失败不应打断交互。
            pass

    @staticmethod
    def _position_view_surfaces_overlay(surfaces):
        if surfaces is None:
            return
        overlay = getattr(surfaces, "canvas_tool_overlay", None)
        if overlay is not None:
            overlay.reposition()

    def _position_canvas_tool_overlay(self):
        overlay = getattr(self, "canvas_tool_overlay", None)
        if overlay is not None:
            overlay.reposition()

    def _bind_overlay_signals(self, overlay):
        """每套悬浮工具条都接齐信号。

        工具条是每视图一份的：只接第一套会让后续视图的框选、EDC、切片积分、
        Z 旋转、坐标与翻转按钮没有任何反应。
        """
        if overlay is None:
            return
        overlay.reset_requested.connect(self.on_camera_view_reset)
        overlay.view_preset_requested.connect(self._set_camera_view_preset)
        overlay.slice_requested.connect(self.on_canvas_axis_slice)
        overlay.return_3d_requested.connect(self.on_return_to_3d_source)
        overlay.focus_requested.connect(self._set_canvas_focus_mode)
        overlay.selection_toggled.connect(self.on_selection_toggled)
        overlay.new_region_requested.connect(self._on_new_region_requested)
        overlay.edc_requested.connect(self._create_edc_result_from_selections)
        overlay.slice_dos_requested.connect(self._create_slice_dos_result_from_selections)
        overlay.rotation_preview.connect(self.on_rotation_angle_preview)
        overlay.rotation_committed.connect(self.on_rotation_angle_changed)
        crop_button = getattr(overlay, "crop_button", None)
        if crop_button is not None:
            crop_button.toggled.connect(self.on_toggle_interactive_box)
        export_button = getattr(overlay, "export_button", None)
        if export_button is not None:
            export_button.clicked.connect(self.export_current_result)
        switch_axes = getattr(overlay, "switch_axes", None)
        if switch_axes is not None:
            switch_axes.toggled.connect(
                lambda _checked: self.request_refresh(
                    RefreshCause.OVERLAY, RenderQuality.EXACT, immediate=True
                )
            )
        switch_flip = getattr(overlay, "switch_flip", None)
        if switch_flip is not None:
            switch_flip.toggled.connect(self.on_toggle_e_flip)

    def _publish_result_page(self, spec):
        """结果页进工作区：不覆盖原视图，优先开新视图并移焦；满 6 个只登记并提示。

        假工作区（测试替身）没有 ``add_result_page`` 时退回旧的 ``add_page``。
        """
        workspace = self.left_workspace
        publisher = getattr(workspace, "add_result_page", None)
        if callable(publisher):
            return publisher(spec)
        return workspace.add_page(spec)

    def _on_view_about_to_blur(self, view_id):
        """视图失焦前：先落盘旧页状态与这个视图的交互状态，再让工具条淡出。

        顺序很关键：底条此刻还指向旧视图的工具条，切换渲染面之后再持久化会把
        新视图的开关与角度写进旧页面。
        """
        surfaces = self.view_surfaces(view_id) if hasattr(self, "view_surfaces") else None
        bulk = bool(self.__dict__.get("_view_bulk_refresh"))
        if surfaces is not None:
            try:
                self._capture_3d_camera_position()
            except Exception:
                pass
            # 失焦前先把这一套画布上的体数据动画干净收尾（还原真实基线显示数组、
            # 摘观察者、补绘一帧），旧视图不会停在半透明 / 空场景；另一侧视图正在
            # 播放的动画不受影响。之后放大模式才捕获 outgoing，快照才是真基线。
            self._cancel_view_volume_animations(surfaces)
            if not bulk and self._view_is_zoomed():
                source = self._capture_blurred_zoom_source(surfaces, view_id)
                if source is not None:
                    self.__dict__["_blurred_zoom_source"] = source
        # 只记住旧视图工具条上的开关与角度，不在这里落盘：换数据源时宿主自己会
        # 持久化页面状态，多存一次会把控件状态写进错误的页面。页面激活时渲染面已经
        # 换到新视图，底条读到的是新视图的控件——旧页面要用这里记下的这一份。
        bar = self.__dict__.get("timeline_bar")
        export = getattr(bar, "export_state", None) if bar is not None else None
        if callable(export):
            try:
                self.__dict__["_blurred_image_state"] = export()
            except Exception:
                pass
        if surfaces is None:
            return
        interaction = getattr(surfaces, "interaction", None)
        overlay = getattr(surfaces, "canvas_tool_overlay", None)
        controllers = (
            (self.__dict__.get("crop_controller"), "crop"),
            (self.__dict__.get("selection_controller"), "selection"),
        )
        if interaction is not None:
            interaction.active_box_mode = self._box_mode()
            interaction.box_click_press = None
            for controller, prefix in controllers:
                popup = getattr(controller, "popup", None) if controller is not None else None
                visible = bool(popup is not None and popup.isVisible())
                setattr(interaction, f"{prefix}_popup_visible", visible)
                setattr(interaction, f"{prefix}_popup_position", popup.pos() if visible else None)
                if visible:
                    popup.hide()
            # 失焦立即复位两个控制器：随后激活的新页面首帧渲染时，不能还带着旧视图的
            # 裁剪 / 框选模式（否则会顺手给新页分配草稿盒）。
            for controller, _prefix in controllers:
                if controller is not None:
                    controller.deactivate()
            self.__dict__["_box_tools_blurred"] = True
        if overlay is None:
            return
        if interaction is not None:
            capture = getattr(overlay, "capture_state", None)
            if callable(capture):
                try:
                    interaction.toolbar_state = capture()
                except Exception:
                    # 捕获失败保留旧值，不清空这个视图记住的状态。
                    pass
        setter = getattr(overlay, "set_focused", None)
        if callable(setter):
            try:
                setter(False, animate=not bulk)
            except TypeError:
                setter(False)

    def _cancel_view_volume_animations(self, surfaces) -> None:
        """让插件会话只收掉绑定在这套渲染面上的动画，失败不影响视图切换。"""
        session = self._plugin_session()
        cancel = getattr(session, "cancel_for_surfaces", None) if session is not None else None
        if not callable(cancel):
            return
        try:
            cancel(surfaces)
        except Exception as exc:
            print(
                f"View blur volume animation cancel failed: {type(exc).__name__}: {exc}"
            )

    def _view_is_zoomed(self) -> bool:
        """当前网格是否处于放大模式；没有网格的测试替身按未放大处理。"""
        grid = self._view_zoom_grid()
        getter = getattr(grid, "is_zoomed", None) if grid is not None else None
        if callable(getter):
            try:
                return bool(getter())
            except Exception:
                return False
        return bool(self.__dict__.get("_view_zoomed", False))

    def _capture_blurred_zoom_source(self, surfaces, view_id):
        """放大模式切焦前，记下旧视图的页面、上下文与真实显示数组快照。

        随后 ``activate_view(V2)`` 会先把活动渲染面切到 V2，再激活页面；到那时
        ``volume_session`` 已经是 V2 的，只有这里预捕获的 outgoing 才是 V1 的画面。
        """
        spec = self.__dict__.get("active_page_spec")
        if spec is None:
            spec = self.__dict__.get("_last_3d_spec")
        context = self.__dict__.get("current_render_context")
        if spec is None or not isinstance(context, dict) or context.get("view") != "3d":
            return None
        volume_session = getattr(surfaces, "volume_session", None)
        try:
            outgoing = transition_display_snapshot(
                self, volume_session=volume_session, spec=spec
            )
        except Exception as exc:
            print(f"View blur display capture failed: {type(exc).__name__}: {exc}")
            outgoing = None
        if outgoing is None:
            return None
        return {
            "spec": spec,
            "context": context,
            "outgoing": outgoing,
            "view_id": view_id,
        }

    def _on_view_focused(self, view_id):
        """视图获得焦点：按这个视图记住的状态恢复工具模式、工具条与浮层。"""
        self.__dict__.pop("_blurred_image_state", None)
        self.__dict__.pop("_use_blurred_image_state", None)
        surfaces = self.view_surfaces(view_id) if hasattr(self, "view_surfaces") else None
        if surfaces is None:
            return
        interaction = getattr(surfaces, "interaction", None)
        overlay = getattr(surfaces, "canvas_tool_overlay", None)
        bulk = bool(self.__dict__.get("_view_bulk_refresh"))
        if interaction is not None:
            interaction.box_click_press = None
            if not self.__dict__.pop("_box_tools_blurred", False):
                # 没经过失焦钩子（例如视图被直接关掉）：先复位，避免旧模式漏进新页面。
                for name in ("crop_controller", "selection_controller"):
                    controller = self.__dict__.get(name)
                    if controller is not None:
                        controller.deactivate()
            mode = interaction.active_box_mode
            try:
                # 按这个视图记住的模式恢复工具；浮窗是否显示由下面的可见性决定。
                self._set_canvas_box_mode(mode)
            except Exception:
                pass
            if not bulk and mode in {"crop", "box_select"}:
                is_crop = mode == "crop"
                controller = self.__dict__.get(
                    "crop_controller" if is_crop else "selection_controller"
                )
                popup = getattr(controller, "popup", None) if controller is not None else None
                prefix = "crop" if is_crop else "selection"
                if popup is not None and getattr(interaction, f"{prefix}_popup_visible", False):
                    try:
                        position = getattr(interaction, f"{prefix}_popup_position", None)
                        anchor = getattr(overlay, "crop_button" if is_crop else "selection_button", None)
                        if position is not None:
                            popup.show_at(position, view_key=view_id)
                        else:
                            popup.show_near(anchor, view_key=view_id)
                    except Exception:
                        pass
        if overlay is not None:
            restore = getattr(overlay, "restore_state", None)
            if callable(restore) and interaction is not None:
                try:
                    restore(interaction.toolbar_state, reopen_panels=not bulk)
                except TypeError:
                    try:
                        restore(interaction.toolbar_state)
                    except Exception:
                        pass
                except Exception:
                    pass
            setter = getattr(overlay, "set_focused", None)
            if callable(setter):
                try:
                    setter(True, animate=not bulk)
                except TypeError:
                    setter(True)
        # 按钮可用性按这个视图的页面重新算一遍。
        try:
            self._update_export_button_states()
        except Exception:
            pass
        try:
            self._update_crop_cursor()
        except Exception:
            pass
        try:
            if self._can_show_interactive_box():
                self._rebuild_interactive_box()
            self._refresh_axis_crop_interaction(
                self.left_workspace.current_spec(), self.current_render_context
            )
            self.plotter.render()
        except Exception:
            # 恢复只是回到失焦前的状态：这一步失败不能打断视图切换。
            pass
        # 放大是全局开关：新聚焦的工具条按全局状态显示，不沿用这个视图失焦时记下的勾选。
        self._sync_view_zoom_tools()

    @staticmethod
    def _copy_camera_position(camera_position):
        try:
            values = camera_position.to_list()
        except AttributeError:
            values = camera_position
        try:
            snapshot = tuple(
                tuple(float(component) for component in vector)
                for vector in values
            )
        except (TypeError, ValueError):
            return None
        return snapshot if len(snapshot) == 3 and all(len(vector) == 3 for vector in snapshot) else None

    def _current_3d_camera_position(self):
        plotter = getattr(self, "plotter", None)
        if plotter is None:
            return None
        try:
            return self._copy_camera_position(plotter.camera_position)
        except Exception:
            return None

    def _capture_3d_camera_position(self, *_args):
        # 交互结束（EndInteractionEvent）也走这里：先停掉 30 Hz 的粗回读，
        # 再按当前相机补一次精确回读。
        self._stop_camera_view_sync_timer()
        plotter = getattr(self, "plotter", None)
        stack = getattr(self, "left_display_stack", None)
        if plotter is None or stack is None or stack.currentWidget() is not plotter:
            return
        snapshot = self._current_3d_camera_position()
        if snapshot is not None:
            self._saved_3d_camera_position = snapshot
            self._sync_camera_view_controls()

    def _restore_3d_camera_position(self):
        snapshot = getattr(self, "_saved_3d_camera_position", None)
        if snapshot is None:
            return
        try:
            self.plotter.camera_position = snapshot
        except Exception:
            pass

    def _apply_default_3d_camera_orientation(self):
        """把相机放到默认等轴方向，保持世界 +Z 的原始索引方向。"""
        plotter = getattr(self, "plotter", None)
        if plotter is None:
            return False
        camera = plotter.camera
        try:
            focal_point = tuple(float(value) for value in camera.focal_point)
            distance = float(camera.distance)
        except (TypeError, ValueError):
            return False
        if not np.isfinite(distance) or distance <= 0.0:
            return False
        try:
            position, view_up = vectors_from_pose(
                DEFAULT_AZIMUTH,
                DEFAULT_ELEVATION,
                DEFAULT_ROLL,
                distance,
                focal_point,
            )
        except (TypeError, ValueError):
            return False

        camera.position = position
        camera.up = view_up
        camera.OrthogonalizeViewUp()
        return True

    def _reset_3d_camera_to_default(self):
        """重置到默认等轴视角并重新取景，不根据坐标值重排索引方向。"""
        plotter = getattr(self, "plotter", None)
        if plotter is None:
            return
        try:
            plotter.reset_camera()
        except Exception:
            return
        if not self._apply_default_3d_camera_orientation():
            return

        # 刚设定的是“未叠加 E 轴翻转开关”的默认姿态；开关打开时再补一次
        # 180°，与下一次普通刷新走同一条路径。
        self._camera_e_flip_applied = False
        self._apply_pending_e_flip_camera()
        self._refresh_camera_view_scene(force_sync=True)

    @staticmethod
    def _render_bounds_signature(context) -> dict:
        """新页渲染上下文的数据体包围盒签名（与裁剪快照里的 bounds 同构）。"""
        return render_bounds_signature(context)

    def _take_inherited_3d_camera(self, spec):
        """取走新页携带的父视图相机快照：只在新渲染面首次出体积时消费一次。"""
        if spec is None:
            return None
        params = getattr(spec, "params", None)
        if not isinstance(params, dict):
            return None
        snapshot = params.pop("inherit_camera_from", None)
        return snapshot if isinstance(snapshot, dict) else None

    def _apply_inherited_3d_camera(self, inherited, *, same_bounds: bool) -> bool:
        """让新页继承父视图的观察朝向，并围绕自己的数据体取景。

        ``same_bounds``（典型裁空）直接沿用父视图的相机位置 / 焦点 / up 与平行投影
        缩放；包围盒变化时先 ``reset_camera`` 取新数据体的居中焦点与适配距离，再按
        父视图单位方向放回相机，保留方位 / 仰角 / 滚转。最后同步 E 翻转标记，避免
        ``_apply_pending_e_flip_camera`` 在下一次刷新时再翻 180°。
        """
        plotter = getattr(self, "plotter", None)
        if plotter is None or not isinstance(inherited, dict):
            return False
        try:
            camera = plotter.camera
            position = tuple(float(value) for value in inherited.get("position") or ())
            focal_point = tuple(float(value) for value in inherited.get("focal_point") or ())
            view_up = tuple(float(value) for value in inherited.get("view_up") or ())
            if len(position) != 3 or len(focal_point) != 3 or len(view_up) != 3:
                return False
            if not same_bounds:
                plotter.reset_camera()
                focal_point = tuple(float(value) for value in camera.focal_point)
                distance = float(camera.distance)
                direction = np.asarray(position, dtype=np.float64) - np.asarray(
                    inherited.get("focal_point") or (), dtype=np.float64
                )
                length = float(np.linalg.norm(direction))
                if (
                    not np.isfinite(length)
                    or length <= 1e-12
                    or not np.isfinite(distance)
                    or distance <= 0.0
                ):
                    return False
                position = tuple(focal_point + direction / length * distance)
            camera.position = position
            camera.focal_point = focal_point
            camera.up = view_up
            try:
                camera.SetParallelProjection(bool(inherited.get("parallel_projection")))
                if same_bounds:
                    camera.SetParallelScale(float(inherited.get("parallel_scale", 1.0)))
            except Exception:
                pass
            camera.OrthogonalizeViewUp()
            try:
                plotter.renderer.ResetCameraClippingRange()
            except Exception:
                pass
            # 与父视图一致：新页首帧已经带着父视图的翻转姿态，不能再翻一次。
            self._camera_e_flip_applied = bool(inherited.get("e_flip_applied"))
            return True
        except Exception as exc:
            print(f"Inherited 3D camera unavailable: {type(exc).__name__}: {exc}")
            return False

    def _apply_pending_e_flip_camera(self):
        desired = bool(self.timeline_bar.switch_flip.isChecked())
        applied = bool(getattr(self, "_camera_e_flip_applied", False))
        if desired == applied:
            return

        try:
            camera = self.plotter.camera
            # Match a vertical trackball drag through half a revolution.  This
            # changes only the viewpoint; the volume actor and X/Y data axes
            # are not rigidly rotated.
            camera.Elevation(180.0)
            camera.OrthogonalizeViewUp()
            try:
                self.plotter.renderer.ResetCameraClippingRange()
            except Exception:
                pass
        except Exception:
            return

        self._camera_e_flip_applied = desired
        snapshot = self._current_3d_camera_position()
        if snapshot is not None:
            self._saved_3d_camera_position = snapshot

    # ------------------------------------------------------------------
    # 「视角」面板：显隐驱动与姿态双向同步（「重置视角」入口在画布工具条）
    # ------------------------------------------------------------------
    def _camera_view_active(self):
        """当前是否确实在显示有效的 3D 场景（与 _render_active_page 的显隐判断同源）。"""
        # 不用 getattr：部分测试用 __new__ 绕过 QWidget 构造，sip 属性查找会抛
        # RuntimeError；实例 __dict__ 查询则安全。
        context = self.__dict__.get("current_render_context")
        if not isinstance(context, dict) or context.get("view") != "3d":
            return False
        plotter = getattr(self, "plotter", None)
        stack = getattr(self, "left_display_stack", None)
        return (
            plotter is not None
            and stack is not None
            and stack.currentWidget() is plotter
        )

    def _set_camera_view_visible(self, visible, *, animate=True):
        page = self.__dict__.get("page_render")
        if page is not None:
            page.set_camera_view_visible(visible, animate=animate)
        overlay = getattr(self, "canvas_tool_overlay", None)
        if overlay is not None:
            overlay.set_3d_active(visible)
            spec = self.left_workspace.current_spec()
            can_return = bool(
                not visible and spec is not None and spec.source_page_id
                and (spec.params.get("source_3d") or self._spec_slice_axis(spec) is not None)
                and self.left_workspace.page_by_id(spec.source_page_id) is not None
            )
            overlay.set_return_active(can_return)
        marker = getattr(self, "orientation_marker", None)
        if marker is not None:
            marker.SetVisibility(bool(visible))

    def _set_camera_view_preset(self, preset):
        if not self._camera_view_active():
            return
        pose = self._current_camera_view_pose()
        if pose is None:
            return
        angles = {
            "3d": (DEFAULT_AZIMUTH, DEFAULT_ELEVATION, DEFAULT_ROLL),
            "xy": (0.0, 89.999, 0.0),
            "xz": (0.0, 0.0, 0.0),
            "yz": (90.0, 0.0, 0.0),
        }.get(str(preset))
        if angles is None:
            return
        for key, button in self.canvas_tool_overlay.preset_buttons.items():
            button.setChecked(key == preset)
        self.on_camera_view_pose_committed(CameraPose(*angles, pose.distance))

    def _set_canvas_focus_mode(self, checked):
        """专注画布：放大当前视图为唯一视图，再点一次回到多视图。

        分析面板与页面树不再隐藏：放大时仍要靠左侧标签换视图。
        """
        self._set_view_zoom(bool(checked))

    def _view_zoom_grid(self):
        workspace = self.__dict__.get("left_workspace")
        return getattr(workspace, "view_grid", None) if workspace is not None else None

    def _view_count(self):
        workspace = self.__dict__.get("left_workspace")
        order = getattr(workspace, "view_order", None) if workspace is not None else None
        if order is not None:
            return len(order)
        grid = self._view_zoom_grid()
        return len(grid.view_ids()) if grid is not None else 0

    def _set_view_zoom(self, zoomed):
        """切换网格的放大模式，并让每一套工具条跟上。"""
        # 放大后 V1 不再可见：按旧视口几何播放的双视图迁移必须成对收尾。
        self._cancel_volume_migration()
        grid = self._view_zoom_grid()
        if grid is not None:
            grid.set_zoomed(bool(zoomed))
        self._sync_view_zoom_tools()
        self._on_canvas_layout_changed()

    def _sync_view_zoom_tools(self):
        """所有视图的工具条同步专注画布：放大状态全局一致，单一视图时整颗按钮收起。"""
        grid = self._view_zoom_grid()
        if grid is None:
            return
        available = self._view_count() >= 2
        if not available and grid.is_zoomed():
            # 只剩一个视图：没有可恢复的多视图布局，按钮也要收起。
            grid.set_zoomed(False)
        zoomed = grid.is_zoomed()
        overlays = []
        for surfaces in (self.__dict__.get("_view_surfaces") or {}).values():
            overlay = getattr(surfaces, "canvas_tool_overlay", None)
            if overlay is not None:
                overlays.append(overlay)
        override = (self.__dict__.get("_surface_overrides") or {}).get("canvas_tool_overlay")
        if override is not None and not any(item is override for item in overlays):
            overlays.append(override)
        for overlay in overlays:
            setter = getattr(overlay, "set_focus_mode", None)
            if callable(setter):
                setter(zoomed)
            setter = getattr(overlay, "set_focus_available", None)
            if callable(setter):
                setter(available)

    def _current_camera_view_pose(self):
        """当前相机的真实姿态读数；相机不可用时返回 None。"""
        plotter = getattr(self, "plotter", None)
        if plotter is None:
            return None
        try:
            camera = plotter.camera
            return pose_from_vectors(camera.position, camera.focal_point, camera.up)
        except Exception:
            return None

    def _sync_camera_view_controls(self, *, force=False):
        """把真实相机姿态回读到「视角」输入框（只读相机，不触发数据计算）。"""
        page = self.__dict__.get("page_render")
        if page is None:
            return
        pose = self._current_camera_view_pose()
        if pose is not None:
            page.sync_camera_pose(pose, force=force)

    def _stop_camera_view_sync_timer(self):
        timer = self.__dict__.get("_camera_view_sync_timer")
        if timer is not None:
            timer.stop()

    def _on_camera_interaction_started(self, *_args):
        """开始拖动/滚轮缩放：按约 30 Hz 回读，让输入框跟着画面走。"""
        timer = self.__dict__.get("_camera_view_sync_timer")
        if timer is None:
            return
        if not self._camera_view_active():
            timer.stop()
            return
        timer.start()

    def _tick_camera_view_sync(self):
        if not self._camera_view_active():
            self._stop_camera_view_sync_timer()
            return
        self._sync_camera_view_controls()

    def _refresh_camera_view_scene(self, *, force_sync=False):
        """相机被改过之后：按需修正裁剪范围并重绘画布。

        只做相机与画布层面的更新，不触发数据计算、去噪、体数据重建或完整刷新。
        """
        plotter = getattr(self, "plotter", None)
        if plotter is None:
            return
        try:
            plotter.renderer.ResetCameraClippingRange()
        except Exception:
            pass
        plotter.render()
        self._capture_3d_camera_position()
        if force_sync:
            self._sync_camera_view_controls(force=True)

    def on_camera_view_pose_committed(self, pose=None, field=None):
        """输入框提交了新的姿态：保留观察中心与距离语义，只改相机姿态。

        ``field`` 给出本次由用户改动的那一项（方位角 / 仰角 / 滚转角 / 距离）：
        只有它采用输入框的值，其余各项沿用相机的精确读数，这样输入框的小数位
        舍入不会反写、累积到相机上。``field`` 为空表示整组姿态都由 ``pose`` 指定。
        """
        if not self._camera_view_active():
            return
        if pose is None:
            page = self.__dict__.get("page_render")
            pose = page.camera_pose() if page is not None else None
        if pose is None:
            return

        plotter = self.plotter
        if field in {"azimuth", "elevation", "roll", "distance"}:
            current = self._current_camera_view_pose()
            if current is not None:
                values = {
                    "azimuth": current.azimuth,
                    "elevation": current.elevation,
                    "roll": current.roll,
                    "distance": current.distance,
                }
                values[field] = getattr(pose, field)
                pose = CameraPose(**values)
        try:
            focal_point = tuple(float(value) for value in plotter.camera.focal_point)
            position, view_up = vectors_from_pose(
                pose.azimuth,
                pose.elevation,
                pose.roll,
                pose.distance,
                focal_point,
            )
        except (TypeError, ValueError):
            return

        camera = plotter.camera
        camera.position = position
        camera.up = view_up
        camera.OrthogonalizeViewUp()
        # 这是绝对姿态设定：E 轴翻转的效果已经体现在当前相机里，
        # 因此不动翻转开关，也不重放 180° 旋转。
        self._refresh_camera_view_scene()

    def on_camera_view_reset(self):
        """「重置视角」：默认方向 + 默认滚转，保留原始索引方向并重新取景。"""
        if not self._camera_view_active():
            return
        self._reset_3d_camera_to_default()
        overlay = getattr(self, "canvas_tool_overlay", None)
        if overlay is not None:
            for key, button in overlay.preset_buttons.items():
                button.setChecked(key == "3d")

    def _update_render_status(self, phase, backend=""):
        phase_text = {
            "preview": "预览",
            "computing": "计算中",
            "complete": "完整",
            "failed": "计算失败",
        }.get(str(phase), str(phase))
        state_label = self.__dict__.get("status_state")
        if state_label is not None:
            state_map = {
                "preview": ("● 预览", theme.WARNING),
                "computing": ("● 计算中", theme.WARNING),
                "complete": ("● 就绪", theme.SUCCESS),
                "failed": ("● 计算失败", theme.DANGER),
            }
            text, color = state_map.get(str(phase), (f"● {phase_text}", theme.TEXT_3))
            state_label.setText(text)
            state_label.setStyleSheet(f"color: {color}; font-size: 10px; background: transparent;")

        self._update_statusbar()

    def _on_refresh_status_changed(self, phase, backend):
        if backend:
            self._last_compute_backend = backend
        self._update_render_status(phase, backend)

    def _sync_gpu_display_backend(self):
        """只在选中 NVIDIA 后端时把逐体素显示映射放到 CUDA；其余保持 CPU 参考路径。"""
        from bandscope.processing import gpu_display

        gpu_display.reset()
        return gpu_display.set_enabled(self.backend_manager.selected_backend_name() == "NVIDIA GPU")

    def on_backend_mode_changed(self, mode):
        previous = self.backend_manager.mode
        selected = self.backend_manager.set_mode(mode)
        if self.settings_dialog is not None:
            self.settings_dialog.set_backend(selected)
        if selected == previous:
            return
        self._sync_gpu_display_backend()
        self.settings.setValue("compute_backend", selected)
        self.backend_manager.clear_caches()
        self._computed_volume_cache.clear()
        self._rotation_cache.clear()
        self._clear_axis_prefix_cache()
        self._second_derivative_volume_cache = None
        self._last_compute_backend = self.backend_manager.selected_backend_name()
        if self.core.raw_data is not None:
            self.request_refresh(RefreshCause.DATA_SOURCE, RenderQuality.EXACT, immediate=True)
            controller = self.__dict__.get("view_controller")
            if controller is not None:
                controller.refresh_all_views()
        else:
            self._update_render_status("complete", self._last_compute_backend)

    def _active_refresh_page_id(self):
        spec = self.left_workspace.current_spec() if hasattr(self, "left_workspace") else None
        if spec is not None:
            return spec.page_id
        # 没有页面（未加载 / 空工作区）时的占位键：不要复用任何真实页面 ID。
        return f"__no_page__:{self._source_cache_namespace()}"

    def _active_refresh_view_id(self):
        """(活动视图 id, 工作区是否管视图)。

        测试替身的工作区没有视图概念（没有 view_order）时返回 (None, False)：这种
        宿主不参与视图判定，也不会因为「没有活动视图」而拒绝渲染。
        """
        workspace = self.__dict__.get("left_workspace")
        if workspace is None or not hasattr(workspace, "view_order"):
            return None, False
        return getattr(workspace, "active_view_id", None), True

    def _active_source_id(self):
        """当前源标识：命名空间 + 原始数组身份。

        同时覆盖切源（命名空间变）与同源定标 / 重设轴替换 core（数组身份变）。
        """
        raw = self.__dict__.get("original_raw_data")
        identity = id(raw) if raw is not None else "none"
        return f"{self._source_cache_namespace()}:{identity}"

    def _active_refresh_target(self):
        """此刻仍然有效的刷新目标：当前页 + 活动视图 + 当前源。"""
        view_id, known = self._active_refresh_view_id()
        return RefreshTarget(
            page_id=self._active_refresh_page_id(),
            view_id=view_id if known else None,
            source_id=self._active_source_id(),
        )

    def _refresh_target_is_current(self, request):
        """晚到结果先验目标：页面 / 视图 / 源任一对不上就作废。"""
        target = getattr(request, "target", None)
        current = self._active_refresh_target()
        if target is None:
            return str(request.page_id) == str(current.page_id)
        return target.matches(current)

    def _has_active_view_for_refresh(self):
        """工作区管视图时必须还有活动视图：最后一个视图关掉后渲染面是停靠隐藏的。"""
        view_id, known = self._active_refresh_view_id()
        return (not known) or view_id is not None

    def _schedule_denoise_followup_refresh(self):
        """去噪完成后的延迟重绘：记下发起时的源，触发时已切源或已无有效视图就静默放弃。"""
        source_id = self._active_source_id()

        def followup():
            if self._active_source_id() != source_id:
                return
            if not self._has_active_view_for_refresh():
                return
            self.request_refresh(RefreshCause.DENOISE, RenderQuality.EXACT, immediate=True)

        QTimer.singleShot(0, followup)

    def _adaptive_preview_interval_ms(self):
        """Preview 定时器不短于上一帧耗时，拖动时不会堆积待处理事件。"""
        last = float(self.__dict__.get("_last_render_ms", 0.0))
        return int(min(250.0, max(66.0, last)))

    def _render_active_page_timed(self, quality, cause=None):
        started = time.perf_counter()
        try:
            self._render_active_page(quality, cause)
            if quality == RenderQuality.EXACT and self.current_render_context is not None:
                self._restore_recipe_scene(self.left_workspace.current_spec())
        finally:
            self._last_render_ms = (time.perf_counter() - started) * 1000.0

    def request_refresh(
        self,
        cause,
        quality=RenderQuality.EXACT,
        *,
        immediate=False,
        interactive=False,
        snapshot=None,
        preview_interval_ms=None,
    ):
        if self._syncing_controls:
            return
        if self.__dict__.get("_source_pending_id"):
            # 新数据源准备途中：登记会话后由提交事务统一触发一次刷新。
            return
        if not self._has_active_view_for_refresh():
            # 最后一个视图已关闭：渲染面停靠隐藏，视觉页刷新不派发也不渲染。
            return
        self._capture_3d_camera_position()
        page_id = self._active_refresh_page_id()
        view_id, _known = self._active_refresh_view_id()
        source_id = self._active_source_id()
        if cause not in {RefreshCause.DISPLAY_MAPPING, RefreshCause.TRANSFER_FUNCTION, RefreshCause.OVERLAY}:
            self._render_context_page_id = None
        values = dict(snapshot or {})
        values.setdefault("rotation_angle", float(self.rotation_angle))
        if interactive:
            preview, exact = self.refresh_coordinator.make_quality_pair(
                page_id, cause, values, view_id=view_id, source_id=source_id
            )
            self._render_exact_ready = False
            self._update_export_button_states()
            self.refresh_coordinator.schedule_interactive(
                preview,
                exact,
                preview_interval_ms=preview_interval_ms or self._adaptive_preview_interval_ms(),
            )
            return

        request = self.refresh_coordinator.make_request(
            page_id, cause, quality, values, view_id=view_id, source_id=source_id
        )
        if quality == RenderQuality.PREVIEW:
            self._render_exact_ready = False
            self._update_export_button_states()
            if immediate:
                self._update_render_status("preview", self._last_compute_backend)
                self.refresh_coordinator.dispatch_now(request)
            else:
                self.refresh_coordinator.schedule_preview(request)
        else:
            self._render_exact_ready = False
            self._update_export_button_states()
            self.refresh_coordinator.schedule_exact(request, immediate=immediate)

    @staticmethod
    def _volume_cache_key(raw_data, t_low, t_up, angle):
        return (
            "time_range",
            My3DAnalyzer._raw_data_identity(raw_data),
            int(t_low),
            int(t_up),
            round(float(angle), 2),
        )

    def _volume_source_descriptor(self, spec, request):
        if spec is None or spec.page_kind in {"control_panel", self.COMPARISON_PAGE_KIND, "slice_dos"}:
            return None
        if self._edc_time_recomputable(spec):
            return None
        raw_data, _coords = self._get_display_state_for_spec(spec)
        if raw_data is None or raw_data.ndim != 4:
            return None

        params = spec.params
        t_low, t_up = self._time_indices_for_spec(spec)
        angle = float(request.snapshot.get("rotation_angle", self.rotation_angle))
        live_axis_source = bool(
            spec.page_kind in {"axis_integral", "axis_integral_crop"}
            and params.get("source_rotation_angle") is None
        )
        key = self._volume_cache_key(raw_data, t_low, t_up, angle)
        needs_compute = t_up > t_low or abs(angle) >= 1e-6
        extra_metadata = {}
        if not needs_compute:
            operation = None
        else:
            operation = "prepare_volume"
        payload = {
            "raw_data": raw_data.values if isinstance(raw_data, ScopedDataVolume) else raw_data,
            "t_low": t_low,
            "t_up": t_up,
            "angle": angle,
        }
        descriptor = scoped_descriptor_from_array(raw_data)
        if descriptor is not None and not descriptor.is_full:
            payload["scope_bounds"] = descriptor.spatial_bounds
            payload["full_shape"] = descriptor.full_shape

        # 派生结果页的动量前缀按冻结来源重建：与渲染路径用同一份合成规格，
        # 缓存键（含固定页名）必须逐字一致，否则每一帧都会重算整段前缀。
        prefix_spec = spec
        if spec.page_kind == self.PLUGIN_DERIVED_PAGE_KIND:
            prefix_spec = synthetic_source_spec_from_params(params)
        frozen_source = (prefix_spec.params.get("source_3d") or {}) if prefix_spec is not None else {}
        frozen_params = frozen_source.get("params") or {}
        frozen_angle = frozen_source.get("rotation_angle")
        needs_source_replay = bool(
            frozen_params.get("crop_regions")
            or frozen_params.get("local_crop_denoise")
            or (
                frozen_source
                and frozen_source.get("page_kind") != "home"
            )
            or (
                not live_axis_source
                and frozen_angle is not None
                and abs(float(frozen_angle) - angle) >= 1e-6
            )
        )
        if prefix_spec is not None and spec.page_kind in {
            "axis_integral",
            "axis_integral_crop",
            self.PLUGIN_DERIVED_PAGE_KIND,
        } and not needs_source_replay:
            resolved = self._resolved_axis_integral_params(prefix_spec)
            prefix_key = self._axis_prefix_cache_key(prefix_spec, resolved, raw_data)
            if self._axis_prefix_cache is None or self._axis_prefix_cache.get("key") != prefix_key:
                operation = "prepare_axis_prefix"
                payload["axis"] = int(resolved["axis_index"])
                extra_metadata.update(
                    {
                        "axis_prefix_key": prefix_key,
                        "axis_prefix_page_id": prefix_spec.page_id,
                        "axis_prefix_axis": int(resolved["axis_index"]),
                    }
                )

        if (
            spec.page_kind == "second_derivative"
            and params.get("source_view") == "3d"
            and not params.get("derivative_source")
        ):
            derivative_axis = int(params.get("derivative_axis", 2))
            coordinate_key = {0: "X", 1: "Y", 2: "E"}[derivative_axis]
            coordinate_values = np.asarray(self.original_coords[coordinate_key], dtype=np.float64)
            if descriptor is not None and not descriptor.is_full and abs(angle) < 1e-6:
                coordinate_values = coordinate_values[descriptor.spatial_slices[derivative_axis]]
            source_signature = ("time_range", t_low, t_up)
            sd_params = params.get("second_derivative_params") or {}
            threshold = float(sd_params.get("threshold", 0.0))
            prepared_shape = (
                descriptor.compact_spatial_shape
                if descriptor is not None
                and not descriptor.is_full
                and abs(angle) < 1e-6
                else tuple(int(size) for size in raw_data.shape[:3])
            )
            derivative_key = (
                tuple(source_signature),
                round(float(angle), 2),
                derivative_axis,
                tuple(int(size) for size in prepared_shape),
                coordinate_values.dtype.str,
                coordinate_values.tobytes(),
                round(threshold, 4),
            )
            cache = self._second_derivative_volume_cache
            raw_identity = self._raw_data_identity(raw_data)
            if (
                cache is None
                or cache.get("raw_identity") != raw_identity
                or cache.get("key") != derivative_key
            ):
                operation = "prepare_second_derivative"
                payload.update({
                    "axis": derivative_axis,
                    "coordinates": coordinate_values,
                    "threshold": threshold,
                })
                extra_metadata.update(
                    {
                        "derivative_key": derivative_key,
                        "derivative_raw_data": raw_data,
                        "derivative_raw_identity": raw_identity,
                    }
                )

        if operation is None:
            return None
        return key, ComputeJob(operation, payload), extra_metadata

    def _dispatch_refresh_request(self, request):
        spec = self.left_workspace.current_spec() or self.left_workspace.home_spec()
        if spec is None or request.page_id != spec.page_id:
            return
        if not self._has_active_view_for_refresh() or not self._refresh_target_is_current(request):
            # 视图已关 / 已换主 / 已切源：这一帧没有有效目标，不画进停靠画布。
            return
        self.rotation_angle = round(float(request.snapshot.get("rotation_angle", self.rotation_angle)), 2)
        if request.cause == RefreshCause.ROTATION and request.quality == RenderQuality.PREVIEW:
            # Keep one preview representation throughout a wheel gesture.  A
            # resampled preview has an axis-aligned box while an actor preview
            # has a rotated box; alternating between them looks like a small
            # rotation followed by a rebound.
            if self._apply_rotation_actor_preview(self.rotation_angle):
                self._finish_ui_refresh(request, self._last_compute_backend)
                return
            if spec.page_kind not in {"home", "axis_integral", "axis_integral_crop"}:
                self._finish_ui_refresh(request, self._last_compute_backend)
                return

        if request.cause == RefreshCause.TRANSFER_FUNCTION:
            signature = self._current_transfer_signature()
            completed = self.__dict__.get("_last_completed_refresh")
            if (request.quality == RenderQuality.EXACT and completed is not None
                    and completed.page_id == request.page_id and completed.quality == RenderQuality.EXACT
                    and signature == self._last_ui_transfer_signature):
                self._finish_ui_refresh(request, self._last_compute_backend)
                return
        if request.cause in {RefreshCause.TRANSFER_FUNCTION, RefreshCause.DISPLAY_MAPPING, RefreshCause.GEOMETRY, RefreshCause.OVERLAY}:
            if (request.cause in {RefreshCause.TRANSFER_FUNCTION, RefreshCause.DISPLAY_MAPPING}
                    and self._schedule_display_mapping_compute(request, spec)):
                return
            self._render_active_page_timed(request.quality, request.cause)
            self._finish_ui_refresh(request, self._last_compute_backend)
            return

        descriptor = self._volume_source_descriptor(spec, request)
        if descriptor is None:
            self._render_active_page_timed(request.quality, request.cause)
            self._finish_ui_refresh(request, self._last_compute_backend)
            return
        cache_key, job, extra_metadata = descriptor
        base_cached = self._computed_volume_cache.get(cache_key) is not None
        def analysis_cache_ready():
            ready = not extra_metadata
            if "axis_prefix_key" in extra_metadata:
                ready = (
                    self._axis_prefix_cache is not None
                    and self._axis_prefix_cache.get("key") == extra_metadata["axis_prefix_key"]
                )
            if "derivative_key" in extra_metadata:
                derivative_cache = self._second_derivative_volume_cache
                ready = (
                    derivative_cache is not None
                    and derivative_cache.get("raw_identity")
                    == extra_metadata["derivative_raw_identity"]
                    and derivative_cache.get("key") == extra_metadata["derivative_key"]
                )
            return ready

        analysis_cached = analysis_cache_ready()
        if base_cached and analysis_cached:
            self._render_active_page_timed(request.quality, request.cause)
            self._finish_ui_refresh(request, self._last_compute_backend)
            return

        def work():
            cached = self._computed_volume_cache.get(cache_key)
            if cached is not None and analysis_cache_ready():
                return ComputeResult(
                    value=cached,
                    backend=self._last_compute_backend,
                    metadata={"cache_key": cache_key, "cache_hit": True},
                )
            result = self.backend_manager.execute(job)
            result.metadata["cache_key"] = cache_key
            result.metadata.update(extra_metadata)
            return result

        self.refresh_coordinator.submit_compute(request, work)

    def _on_refresh_result(self, request, result):
        page_id = str(request.page_id)
        is_lazy_scope_denoise = (
            request.cause in {RefreshCause.DENOISE, RefreshCause.DATA_SCOPE}
            and page_id.startswith(self.SCOPE_DENOISE_PAGE_PREFIX)
        )
        is_global_denoise = (
            request.cause == RefreshCause.DENOISE
            and (
                request.page_id == self.GLOBAL_DENOISE_PAGE_ID
                or page_id.startswith(f"{self.GLOBAL_DENOISE_PAGE_ID}:")
            )
        )
        if (
            (is_lazy_scope_denoise or is_global_denoise)
            and request.snapshot.get("source_id") != id(self.original_raw_data)
        ):
            return

        if is_lazy_scope_denoise:
            scope_id = str(request.snapshot.get("scope_id", ""))
            signature = str(request.snapshot.get("denoise_signature", ""))
            if signature != self.shared_denoise_signature:
                return
            if (
                request.snapshot.get("roi_commit")
                and self.__dict__.get("_pending_roi_scope_id") != scope_id
            ):
                return
            self._pending_scope_denoise_keys.discard((scope_id, signature))
            try:
                self._store_scope_denoise_result(scope_id, result.value, signature)
            except Exception as exc:
                self._on_refresh_failed(request, str(exc))
                return
            self.shared_denoise_version += 1
            if request.snapshot.get("roi_commit"):
                self._invalidate_scope_render_state()
            else:
                self._invalidate_denoise_dependents()
            if request.snapshot.get("roi_commit"):
                home_spec = self.left_workspace.home_spec()
                descriptor = self._scope_for_id(scope_id)
                if home_spec is not None and descriptor is not None:
                    home_spec.data_scope_id = descriptor.scope_id
                    home_spec.params["data_scope_label"] = descriptor.label
                    self._refresh_scope_hint(home_spec)
                    self.clip_ranges = list(descriptor.spatial_bounds)
                    self.home_slice_info = None
                    self._sync_slice_edits_from_logical_bounds(self.clip_ranges)
                    self._persist_home_page_state(home_spec)
                self._pending_roi_scope_id = None
            active_spec = self.left_workspace.current_spec()
            if (
                active_spec is not None
                and (
                    getattr(active_spec, "data_scope_id", self.FULL_SCOPE_ID) == scope_id
                    or bool(request.snapshot.get("roi_commit"))
                )
            ):
                self._schedule_denoise_followup_refresh()
            return

        if is_global_denoise:
            expected_signature = request.snapshot.get("denoise_signature")
            if expected_signature != self._pending_denoise_signature:
                return
            scope_id = str(request.snapshot.get("scope_id", self.FULL_SCOPE_ID))
            pending_scope_id = str(
                self.__dict__.get("_pending_denoise_scope_id")
                or self.FULL_SCOPE_ID
            )
            if scope_id != pending_scope_id:
                return
            try:
                self._commit_shared_denoise(
                    result.metadata.get("denoise_methods", self._pending_denoise_methods or ()),
                    result.value,
                    expected_signature,
                    scope_id,
                )
            except Exception as exc:
                self._on_refresh_failed(request, str(exc))
                return
            self._last_compute_backend = result.backend
            self._render_exact_ready = False
            self.page_render.set_denoise_execution_state("applied")
            self._update_export_button_states()
            # Any page job queued while denoising was based on the previous
            # shared source.  Drop it before the coordinator starts pending
            # work, then issue one exact job against the committed source.
            self.refresh_coordinator.cancel_page(self._active_refresh_page_id())
            # The coordinator emits the denoise job's "complete" status after
            # this slot returns.  Queue the dependent page refresh so its own
            # computing/complete status remains authoritative.
            self._schedule_denoise_followup_refresh()
            return

        if not self._refresh_target_is_current(request):
            # 页面 / 视图 / 源已经变了：晚到结果不写缓存、不渲染、不改状态栏。
            return

        display_cache = result.metadata.get("display_cache")
        if display_cache is not None and request.page_id == self._active_refresh_page_id():
            self._cache_display_fields(*display_cache)
        cache_key = result.metadata.get("cache_key")
        value = result.value
        if isinstance(value, dict):
            volume_value = value.get("volume")
        else:
            volume_value = value
        if cache_key is not None and volume_value is not None:
            self._computed_volume_cache.put(cache_key, volume_value)
        if isinstance(value, dict) and "axis_prefix_key" in result.metadata:
            self._axis_prefix_cache = {
                "key": result.metadata["axis_prefix_key"],
                "page_id": result.metadata["axis_prefix_page_id"],
                "axis_index": result.metadata["axis_prefix_axis"],
                "prefix": value["prefix"],
            }
        if isinstance(value, dict) and "derivative_key" in result.metadata:
            self._second_derivative_volume_cache = {
                "raw_data": result.metadata["derivative_raw_data"],
                "raw_identity": result.metadata["derivative_raw_identity"],
                "key": result.metadata["derivative_key"],
                "data": value["derivative"],
            }
        if request.page_id != self._active_refresh_page_id():
            return
        self._last_compute_backend = result.backend
        # A late rotation preview uses its own snapshot without moving the dial back.
        latest_rotation = self.rotation_angle
        try:
            self.rotation_angle = round(float(
                request.snapshot.get("rotation_angle", latest_rotation)
            ), 2)
            self._render_active_page(request.quality, request.cause)
        finally:
            self.rotation_angle = latest_rotation
        self._finish_ui_refresh(request, result.backend)

    def _on_refresh_failed(self, request, message):
        page_id = str(request.page_id)
        is_lazy_scope_denoise = (
            request.cause in {RefreshCause.DENOISE, RefreshCause.DATA_SCOPE}
            and page_id.startswith(self.SCOPE_DENOISE_PAGE_PREFIX)
        )
        is_global_denoise = (
            request.cause == RefreshCause.DENOISE
            and (
                request.page_id == self.GLOBAL_DENOISE_PAGE_ID
                or page_id.startswith(f"{self.GLOBAL_DENOISE_PAGE_ID}:")
            )
        )
        if (
            (is_lazy_scope_denoise or is_global_denoise)
            and request.snapshot.get("source_id") != id(self.original_raw_data)
        ):
            return

        if not is_lazy_scope_denoise and not is_global_denoise:
            # 普通页面刷新：目标已失效的失败回调不改新页的精确帧状态与状态栏。
            if not self._refresh_target_is_current(request):
                return

        if is_lazy_scope_denoise:
            failed_scope_id = str(request.snapshot.get("scope_id", ""))
            signature = str(request.snapshot.get("denoise_signature", ""))
            if signature != self.shared_denoise_signature:
                return
            if (
                request.snapshot.get("roi_commit")
                and self.__dict__.get("_pending_roi_scope_id") != failed_scope_id
            ):
                return
            self._pending_scope_denoise_keys.discard((failed_scope_id, signature))
            if request.snapshot.get("roi_commit"):
                self._discard_roi_scope(
                    failed_scope_id,
                    cancel_task=False,
                    clear_cache=False,
                    clear_pending=True,
                )
            self._render_exact_ready = True
        if is_global_denoise:
            if request.snapshot.get("denoise_signature") != self._pending_denoise_signature:
                return
            self._pending_denoise_methods = None
            self._pending_denoise_signature = None
            self._pending_denoise_scope_id = None
            # The previously committed global source is still valid and visible.
            self._render_exact_ready = True
            self.page_render.set_denoise_execution_state("error", str(message))
        elif not is_lazy_scope_denoise:
            self._render_exact_ready = False
        self._update_export_button_states()
        self._update_render_status("failed", self.backend_manager.selected_backend_name())
        self._last_refresh_failure = (request, str(message))
        self.refreshFailed.emit(request, str(message))
        print(f"Refresh failed ({request.page_id}): {message}")

    def _background_jobs_block_exact_refresh(self):
        """增强 ROI / 显示统计仍在途、且仍指向当前目标时，精确帧才算「还在算」。"""
        current = self._active_refresh_target()
        for job_key, target_key in (
            ("_enhancement_roi_job", "_enhancement_roi_target"),
            ("_display_stats_job", "_display_stats_target"),
        ):
            if self.__dict__.get(job_key) is None:
                continue
            target = self.__dict__.get(target_key)
            if target is None or target.matches(current):
                return True
        return False

    def _finish_ui_refresh(self, request, backend):
        if request.quality == RenderQuality.EXACT:
            if not self._background_jobs_block_exact_refresh():
                self._render_exact_ready = True
                self._update_render_status("complete", backend)
            else:
                self._render_exact_ready = False
                self._update_render_status("computing", backend)
        else:
            self._update_render_status("preview", backend)
        self._last_completed_refresh = request
        self._last_refresh_failure = None
        self.refresh_coordinator.mark_presented(request)
        self._update_export_button_states()
        self.refreshFinished.emit(request)

    def _current_transfer_signature(self):
        effect_signature = self._plugin_effect_signature()
        enhancement_getter = getattr(self, "_enhancement_state", None)
        enhancement = enhancement_getter() if enhancement_getter is not None else None
        if enhancement:
            effect_signature = (effect_signature, repr(enhancement))
        style_getter = getattr(self, "_enhancement_ui_style", None)
        display_signature = (style_getter() if style_getter is not None else (
            tuple(self._get_display_levels()), self.page_render.get_display_style()["opacity_mode"],
        ))
        return (
            tuple(self._get_display_levels()),
            (str(self.page_render.get_display_style()["opacity_mode"]), repr(display_signature)),
            str(self.page_render.get_selected_cmap()),
            VisualEngine.locked_data_range(),
            # 插件参数只改变不透明度，不改数据；不把它算进签名的话，改一条平带
            # 会被判成“传输函数没变”而整帧跳过。
            (effect_signature, repr(self.__dict__.get("render_quality"))),
        )

    # ------------------------------------------------------------------
    # 扩展（插件）接入
    # ------------------------------------------------------------------
    def _plugin_session(self):
        return self.__dict__.get("plugin_session")

    def _path_slices(self):
        return self.__dict__.get("path_slice_controller")

    def _plugin_effect_signature(self):
        """当前插件参数的指纹，供传输函数签名判断“这一帧要不要重画”。"""
        # 用 __dict__ 取：这个方法也会被只填了部分属性的测试桩调用。
        session = self.__dict__.get("plugin_session")
        if session is None:
            return None
        parts = []
        for record in session.manager.plugins():
            if record.instance is None:
                continue
            try:
                state = record.instance.export_state()
            except Exception:
                state = None
            parts.append((record.plugin_id, repr(state)))
        return tuple(parts)

    def _update_plugin_button_state(self):
        """插件管理入口：只有管理器自身无法构造时才禁用。

        登记表损坏、迁移失败或单个插件加载失败都不该挡住管理入口——这些正是
        需要进设置页看诊断、做恢复的情况。
        """
        dialog = self.settings_dialog
        if dialog is None:
            return
        available = self.__dict__.get("plugin_session") is not None
        tooltip = (
            "安装、卸载及启用/停用插件"
            if available else "插件管理不可用：扩展模块未能初始化。"
        )
        dialog.set_page_available("plugins", available, tooltip)

    def open_plugin_manager(self):
        """在设置窗口中打开插件管理面板（安装 / 启用停用 / 卸载 / 恢复）。"""
        session = self.__dict__.get("plugin_session")
        if session is None:
            return None
        dialog = self.open_settings()
        dialog.select_page("plugins")
        return dialog.plugins

    def add_plugin_result_page(self, *, title, source_page_id, source_title, data_scope_id, params):
        """插件分析结果页：唯一标题、挂在来源页下、**不切换**当前页。

        结果属于提交任务时的来源页与快照。来源页所在的数据源不是当前活动源时，
        结果登记回那份工作区（切回去就能看到），不打断用户当前查看的数据。
        """
        return self._add_plugin_snapshot_page(
            title=title,
            source_page_id=source_page_id,
            source_title=source_title,
            data_scope_id=data_scope_id,
            params=params,
            page_kind=self.PLUGIN_CURVE_PAGE_KIND,
        )

    def add_plugin_curves_page(self, *, title, source_page_id, source_title, data_scope_id, params):
        """插件曲线组结果页：先校验快照，合格才登记；不合格返回 None。

        params = {"plugin_analysis": {...},
                  "curves": {"xlabel": str, "ylabel": str,
                             "series": [{"label": str, "x_data": [...], "y_data": [...]}, ...]}}
        数据只来自快照：不重算、不依赖当前数据；NaN 是声明过的缺失点。
        """
        if normalize_curves(params) is None:
            return None
        return self._add_plugin_snapshot_page(
            title=title,
            source_page_id=source_page_id,
            source_title=source_title,
            data_scope_id=data_scope_id,
            params=params,
            page_kind=self.PLUGIN_CURVES_PAGE_KIND,
        )

    def add_plugin_map_page(self, *, title, source_page_id, source_title, data_scope_id, params):
        """插件二维结果页：先校验形状与坐标，合格才登记；不合格返回 None。

        params = {"plugin_analysis": {...},
                  "map": {"x": [...], "y": [...], "data": [[...], ...],
                          "xlabel": str, "ylabel": str, "value_label": str,
                          "value_unit": str, "x_unit": str, "y_unit": str}}
        data.shape 必须等于 (len(x), len(y))；不拼接、不截断、不补齐。
        """
        if normalize_map(params) is None:
            return None
        return self._add_plugin_snapshot_page(
            title=title,
            source_page_id=source_page_id,
            source_title=source_title,
            data_scope_id=data_scope_id,
            params=params,
            page_kind=self.PLUGIN_MAP_PAGE_KIND,
        )

    def _add_plugin_snapshot_page(
        self, *, title, source_page_id, source_title, data_scope_id, params, page_kind
    ):
        """冻结快照结果页的唯一登记入口：唯一标题、挂在来源页下、不切换当前页。

        来源页所在的数据源不是当前活动源时，结果登记回那份工作区（切回去就能
        看到），不打断用户当前查看的数据。
        """
        manager = self.__dict__.get("source_manager")
        owner = self._session_for_page(source_page_id) if manager is not None else None
        if owner is not None and not manager.is_active(owner.session_id):
            spec = self._add_page_to_session(
                owner,
                title=title,
                page_kind=page_kind,
                source_module="plugin_analysis",
                source_page_id=source_page_id,
                source_title=source_title,
                data_scope_id=data_scope_id,
                params=params,
            )
            if spec is not None:
                self._toast_success(
                    "分析完成",
                    f"{spec.title}（在「{owner.alias}」的页面树中查看）",
                )
            return spec

        spec = AnalysisPageSpec(
            page_id=self._make_page_id(),
            title=self._make_unique_page_title(title),
            page_kind=page_kind,
            source_module="plugin_analysis",
            source_page_id=source_page_id,
            source_title=source_title,
            data_scope_id=data_scope_id,
            params=dict(params or {}),
        )
        self._seed_control_state_for_spec(spec)
        self.left_workspace.add_page_inactive(spec)
        self._toast_success("分析完成", f"{spec.title}（在左侧页面树中查看）")
        return spec

    def add_plugin_derived_page(self, *, title, plugin_id, action_id, source, params):
        """插件派生结果页：冻结空间来源，时间区间由新页面独立持有。"""
        spec_params = {
            "source_page_id": str(source.source_page_id),
            "source_page_kind": str(source.source_page_kind),
            DERIVED_SOURCE_KEY: source.to_mapping(),
            DERIVED_PLUGIN_KEY: str(plugin_id),
            DERIVED_ACTION_KEY: str(action_id),
            DERIVED_PARAMS_KEY: dict(params or {}),
        }
        spec = AnalysisPageSpec(
            page_id=self._make_page_id(),
            title=self._make_unique_page_title(title),
            page_kind=self.PLUGIN_DERIVED_PAGE_KIND,
            source_module="plugin_derived",
            source_page_id=str(source.source_page_id),
            source_title=str(source.source_title or ""),
            data_scope_id=str(source.scope_id or self.FULL_SCOPE_ID),
            params=spec_params,
        )
        self._seed_control_state_for_spec(spec)
        self._publish_result_page(spec)
        return spec.page_id

    def commit_derived_page_params(self, spec, *, params, title):
        """提交一次派生页参数更新：写回参数、刷新自动标题并重算。

        自动标题只更新底层默认值，用户改过名时保留显示名（``_apply_auto_page_title``）；
        其他页面保留各自参数。
        """
        if spec is None:
            return
        spec.params[DERIVED_PARAMS_KEY] = dict(params or {})
        if title:
            self._apply_auto_page_title(spec, str(title))
        self.left_workspace.update_page(
            spec.page_id,
            params=spec.params,
            source_page_id=spec.source_page_id,
        )
        session = self._plugin_session()
        if session is not None:
            session.invalidate_derived_page(spec.page_id)
        self.global_refresh()

    def _notify_plugin_load_issues(self):
        """把加载失败与启动说明告诉用户；不重复弹同一错误。

        这个函数由 QTimer 调起，抛出异常会被 PyQt 当成未捕获异常直接结束进程，
        所以整体再兜一层。停用或待卸载的插件不算“未加载”，不弹提示。
        """
        try:
            session = self._plugin_session()
            toast = self.__dict__.get("toast_manager")
            if session is None:
                return
            notes = []
            for record in session.manager.plugins():
                if not record.load_error or record.ready:
                    continue
                if not record.enabled or record.pending_removal or record.unconfirmed_reason:
                    continue
                notes.append(f"插件「{record.plugin_id}」未加载：{record.load_error}")
            for note in session.manager.notes():
                notes.append(note)
            for text in notes:
                if toast is not None:
                    try:
                        toast.show(text, level="warning", title="插件")
                        continue
                    except Exception:
                        pass
                print(text)
        except Exception as exc:
            print(f"Extension notice failed: {type(exc).__name__}: {exc}")

    def _plugin_render_context(self, render_context, *, stride=1, energy_length=None):
        """构建插件上下文、通知插件，并返回对齐到体素的一维倍率。

        返回 ``(context, multiplier)``；``multiplier`` 为 None 表示走原有渲染。
        ``energy_length`` 给出本次渲染的能量体素数，长度不符时按“不生效”处理：
        插件异常绝不能让 3D 视图打不开。
        """
        frozen = self._recipe_frozen_multiplier(render_context, stride=stride)
        if frozen is not None:
            return None, frozen
        session = self._plugin_session()
        if session is None or not session.manager.records:
            return None, None
        try:
            context = session.build_context(self, render_context)
            session.notify_context(context)
            multiplier = session.voxel_multiplier(
                context, render_context, stride=stride
            )
        except Exception as exc:
            print(f"Plugin context error: {exc}")
            return None, None
        if (
            multiplier is not None
            and energy_length is not None
            and len(multiplier) != int(energy_length)
        ):
            print(
                f"Plugin multiplier length {len(multiplier)} does not match the "
                f"rendered energy axis {int(energy_length)}; effect skipped."
            )
            return context, None
        return context, multiplier

    def _maybe_start_volume_intro(self):
        """新数据首次三维渲染后启动入场叠加层；这是插件能力，失败不影响渲染。

        标志由数据源层在真正加载文件时置位，这里取走即清：同一次加载只播放一次，
        后续的普通刷新不会重播。
        """
        if not self.__dict__.pop("_pending_volume_intro", False):
            return
        session = self._plugin_session()
        if session is None:
            return
        try:
            session.begin_volume_intro()
        except Exception as exc:
            print(f"Volume intro unavailable: {exc}")

    def bind_all_events(self):
        self.crop_controller.apply_requested.connect(self.on_cut)
        self.crop_controller.selection_changed.connect(self._on_crop_selection_changed)
        self.selection_controller.selection_changed.connect(self._on_selection_selection_changed)
        self.selection_controller.entries_changed.connect(self._on_selection_entries_changed)
        self.timeline_bar.slider_time.valueChanged.connect(
            lambda value: self.on_time_slider_changed(value)
        )
        # 悬浮工具条的信号（含裁剪 / 裁空 / 导出 / 坐标 / 翻转 / 旋转）由
        # _bind_overlay_signals 在每套渲染面创建时接齐：只在这里接第一套的话，
        # 第 2~6 个视图的这些按钮就没有任何反应。
        path_button = getattr(self.path_slice_controller, "button", None)
        if path_button is not None:
            path_button.toggled.connect(
                lambda checked: checked and self.canvas_tool_overlay.close_selection_panel()
            )

        # 「输出色带」菜单选中另一条色带：只在这里接一次精确刷新（同色带重选不发信号）。
        self.page_render.colormap_changed.connect(
            lambda: self.request_refresh(RefreshCause.TRANSFER_FUNCTION, RenderQuality.EXACT, immediate=True)
        )
        self.page_render.s_low.valueChanged.connect(self.schedule_render_levels_refresh)
        self.page_render.s_gamma.valueChanged.connect(self.schedule_render_levels_refresh)
        self.page_render.s_up.valueChanged.connect(self.schedule_render_levels_refresh)
        self.page_render.s_cmap_low.valueChanged.connect(self.schedule_render_levels_refresh)
        self.page_render.s_cmap_high.valueChanged.connect(self.schedule_render_levels_refresh)
        self.page_render.s_low.sliderReleased.connect(self.flush_render_levels_refresh)
        self.page_render.s_gamma.sliderReleased.connect(self.flush_render_levels_refresh)
        self.page_render.s_up.sliderReleased.connect(self.flush_render_levels_refresh)
        self.page_render.s_cmap_low.sliderReleased.connect(self.flush_render_levels_refresh)
        self.page_render.s_cmap_high.sliderReleased.connect(self.flush_render_levels_refresh)
        self.page_render.denoise_edited.connect(self._on_denoise_edited)
        self.page_render.denoise_committed.connect(self.on_apply_denoise)
        self.page_render.set_denoise_execution_state("idle")
        self.page_render.camera_pose_committed.connect(self.on_camera_view_pose_committed)

        self.time_interval_controller.intervalChanged.connect(
            lambda: self.on_time_interval_changed()
        )
        self.time_interval_controller.intervalCommitted.connect(
            lambda: self.flush_time_interval_refresh()
        )
        self.time_interval_controller.lockChanged.connect(
            lambda locked: self.on_time_interval_lock_changed(locked)
        )
        # 区间控件的约束、联动与刷新时机统一由 axis_interval_controller 决定：
        # 拖动只发预览，释放/输入提交才发精确刷新，一次操作只落定一次。
        self.axis_interval_controller.intervalChanged.connect(self.schedule_axis_refresh)
        self.axis_interval_controller.intervalCommitted.connect(self.flush_axis_refresh)
        self.axis_interval_controller.lockChanged.connect(self.on_axis_lock_changed)
        self.timeline_bar.layoutChanged.connect(self._on_canvas_layout_changed)

        self.left_workspace.page_tree.source_assignment_requested.connect(
            self.on_source_assignment_requested
        )
        self.left_workspace.page_activated.connect(self.on_result_page_activated)
        self.left_workspace.group_page_activation_requested.connect(
            self._on_group_page_activation_requested
        )
        self.left_workspace.page_added.connect(self._on_recipe_page_added)
        self.left_workspace.page_added.connect(self._register_page_with_session)
        self.left_workspace.page_closed.connect(self.on_result_page_closed)
        self.left_workspace.source_close_requested.connect(self._on_source_close_requested)
        self.left_workspace.page_updated.connect(self.on_result_page_updated)
        self.left_workspace.page_rename_requested.connect(self._rename_page)
        self.left_workspace.page_restore_name_requested.connect(self._restore_page_auto_title)

    def _initialize_result_workspace(self):
        # 启动时还没有数据源：放一个不可删除的占位根页面；第一份数据加载时
        # 会把它整体换出，换成属于该数据源的根页面。
        home_spec = self._build_home_page(closeable=False)
        self.left_workspace.set_home_page(home_spec)
        self.active_page_spec = home_spec
        self.last_visual_page_id = home_spec.page_id
        home_spec.params["control_state"] = self._capture_control_state()

    def _select_control_page(self, index):
        # 夹紧下标：旧设置或脚本可能仍传来多标签页时代的编号。
        index = max(0, min(int(index), self.page_container.count() - 1))
        self.page_container.setCurrentIndex(index)
        if not self._syncing_controls:
            self._persist_page_ui_state()

    def _clone_coords(self, coords=None):
        source = coords if coords is not None else self.core.coords
        return {
            key: None if value is None else np.array(value, copy=True)
            for key, value in source.items()
        }

    def _initialize_data_scopes(self):
        self.data_scopes = {}
        self._scope_generation = 0
        self._scope_committed_signatures = {}
        if self.original_raw_data is None:
            return
        descriptor = DataScopeDescriptor.full(self.original_raw_data.shape)
        self.data_scopes[descriptor.scope_id] = descriptor
        # 可重建的 ROI / 去噪结果缓存：每个源一个缓存对象，预算由会话管理器
        # 按源数平分全应用总预算（min(4 GiB, 物理内存×20%)），不逐源倍增。
        self._scope_data_cache = ArrayLRUCache()
        self._local_crop_denoise_cache = ArrayLRUCache()
        self._scope_committed_signatures[descriptor.scope_id] = self._denoise_signature([])

    def _full_domain_spatial_shape(self):
        original = self.__dict__.get("original_raw_data")
        if original is not None:
            return tuple(int(size) for size in original.shape[:3])
        core = self.__dict__.get("core")
        raw_data = getattr(core, "raw_data", None) if core is not None else None
        if raw_data is None:
            return None
        return tuple(int(size) for size in raw_data.shape[:3])

    def _scope_for_id(self, scope_id=None):
        normalized = str(scope_id or self.FULL_SCOPE_ID)
        descriptor = self.__dict__.get("data_scopes", {}).get(normalized)
        if descriptor is not None:
            return descriptor
        if self.original_raw_data is None:
            return None
        if normalized == self.FULL_SCOPE_ID:
            return DataScopeDescriptor.full(self.original_raw_data.shape)
        # Never reinterpret a missing ROI page as a full-data page. Doing so
        # pairs the full source array with the page's old ROI display bounds,
        # which visually squeezes/clips the whole volume into the ROI.
        return None

    def _scope_for_spec(self, spec=None):
        return self._scope_for_id(getattr(spec, "data_scope_id", self.FULL_SCOPE_ID))

    def _scope_cache_key(self, scope_id, signature=None):
        # 跨源注册与缓存归属用 (数据源, 数据域, 处理签名) 组合键；scope_id 本身
        # 保持会话内局部标识（full / roi-N）。
        return (
            self._source_cache_namespace(),
            str(scope_id),
            str(signature or self.shared_denoise_signature),
        )

    def _scope_values(self, descriptor, *, signature=None):
        if descriptor is None or self.original_raw_data is None:
            return None
        methods = self._normalize_denoise_methods(self.global_denoise_methods)
        if not methods:
            return descriptor.extract(self.original_raw_data)

        if descriptor.is_full and self.shared_denoised_raw_data is not None:
            return self.shared_denoised_raw_data

        cache_key = self._scope_cache_key(descriptor.scope_id, signature)
        cache = self.__dict__.get("_scope_data_cache")
        cached = cache.get(cache_key) if cache is not None else None
        if cached is not None:
            return cached

        committed_signature = self.__dict__.get(
            "_scope_committed_signatures",
            {},
        ).get(descriptor.scope_id)
        if cache is not None and committed_signature:
            committed = cache.get(
                self._scope_cache_key(descriptor.scope_id, committed_signature)
            )
            if committed is not None:
                return committed

        # A scope that has not yet run the newly shared pipeline stays usable
        # with its immutable raw ROI while its lazy background job is queued.
        return descriptor.extract(self.original_raw_data)

    def _register_roi_scope(self, index_bounds):
        if self.original_raw_data is None:
            raise ValueError("No source data is loaded.")
        self._scope_generation += 1
        scope_id = f"roi-{self._scope_generation}"
        descriptor = DataScopeDescriptor(
            scope_id=scope_id,
            full_shape=tuple(int(size) for size in self.original_raw_data.shape),
            bounds=tuple(int(value) for value in index_bounds),
            generation=self._scope_generation,
        )
        self.data_scopes[scope_id] = descriptor
        self._scope_committed_signatures[scope_id] = self._denoise_signature([])
        return descriptor

    def _scope_title_suffix(self, descriptor):
        if descriptor is None or descriptor.is_full:
            return ""
        return f" [{descriptor.label}]"

    def _assign_scope_to_spec(self, spec, source_spec=None):
        if spec is None:
            return
        if source_spec is None and getattr(spec, "source_page_id", None):
            source_spec = self.left_workspace.page_by_id(spec.source_page_id)
        if source_spec is None:
            source_spec = self.left_workspace.current_spec() or self.left_workspace.home_spec()
        scope_id = getattr(source_spec, "data_scope_id", self.FULL_SCOPE_ID)
        spec.data_scope_id = str(scope_id or self.FULL_SCOPE_ID)
        descriptor = self._scope_for_spec(spec)
        if descriptor is not None:
            spec.params["data_scope_label"] = descriptor.label
            suffix = self._scope_title_suffix(descriptor)
            base = spec.auto_title if spec.auto_title is not None else spec.title
            if suffix and not str(base).endswith(suffix):
                base = f"{base}{suffix}"
            self._apply_auto_page_title(spec, base)

    def _refresh_scope_hint(self, spec):
        """数据范围变化后刷新该页在树里的提示，不动页面身份与顺序。"""
        workspace = getattr(self, "left_workspace", None)
        if workspace is None or spec is None:
            return
        refresh_row = getattr(workspace, "refresh_page_row", None)
        if refresh_row is not None:
            refresh_row(spec.page_id)

    def _referenced_scope_descriptors(self, extra=None):
        scope_ids = {self.FULL_SCOPE_ID}
        workspace = getattr(self, "left_workspace", None)
        if workspace is not None:
            scope_ids.update(
                str(getattr(spec, "data_scope_id", self.FULL_SCOPE_ID))
                for spec in getattr(workspace, "page_specs", {}).values()
            )
        descriptors = [self._scope_for_id(scope_id) for scope_id in scope_ids]
        if extra is not None:
            descriptors.append(extra)
        deduped = {}
        for descriptor in descriptors:
            if descriptor is not None:
                deduped[descriptor.scope_id] = descriptor
        return list(deduped.values())

    def _persist_active_page_state(self):
        self._persist_page_ui_state(self.active_page_spec)

    @staticmethod
    def _copy_state(value):
        return copy.deepcopy(value)

    def _current_visual_spec(self):
        target_page_id = self.last_visual_page_id or self.left_workspace.home_page_id
        target_spec = self.left_workspace.page_by_id(target_page_id)
        return target_spec or self.left_workspace.home_spec()

    def _current_home_source_spec(self):
        """Home-type page (home or a crop page) that is the current 3D data source."""
        current = self.left_workspace.current_spec()
        if current is not None and current.page_kind == "home":
            return current
        return self.left_workspace.home_spec()

    def _control_state_owner(self, spec=None):
        candidate = spec or self.active_page_spec or self.left_workspace.current_spec()
        if candidate is not None and candidate.page_kind != "control_panel":
            return candidate
        return self._current_visual_spec()

    def _capture_control_state(self):
        # 切视图时旧页面的开关与角度已经在失焦那一刻记下（渲染面换掉之后底条读的是
        # 新视图的控件）。只有页面激活那一次持久化可以用这份记忆：别的调用（比如给
        # 新结果页播种控件状态）必须读当前底条，否则会继承旧视图的开关与角度。
        image_state = None
        if self.__dict__.pop("_use_blurred_image_state", False):
            image_state = self.__dict__.pop("_blurred_image_state", None)
        if image_state is None:
            image_state = self.timeline_bar.export_state()
        return {
            "active_control_tab": int(self.page_container.currentIndex()),
            "image": image_state,
            "render": self._enhancement_export_render_state(self.page_render.export_state()),
            "denoise_detail": self.page_control_blank.export_state(),
        }

    def _capture_global_denoise_control_state(self):
        detail_state = self.page_control_blank.export_state()
        pipeline_state = self.page_render.denoise_pipeline.export_state()
        legacy_controls = {
            key: self._copy_state(detail_state.get(key) or {})
            for key in self.DENOISE_CONTROL_STATE_KEYS
        }
        return {
            "nodes": self._copy_state(pipeline_state.get("nodes") or []),
            "methods": self._copy_state(self.page_render.get_denoise_settings()),
            "legacy_controls": legacy_controls,
        }

    def _render_state_with_global_denoise(self, render_state, denoise_state):
        merged = self._copy_state(render_state) or {}
        denoise_state = denoise_state or {}
        legacy_controls = denoise_state.get("legacy_controls")
        if legacy_controls is None:
            legacy_controls = {
                key: self._copy_state(denoise_state.get(key) or {})
                for key in self.DENOISE_CONTROL_STATE_KEYS
            }
        if "nodes" in denoise_state:
            pipeline_state = {"nodes": self._copy_state(denoise_state.get("nodes") or [])}
        else:
            methods = list(denoise_state.get("methods") or ())
            pipeline_state = {"methods": self._copy_state(methods)}
            methods.extend(["None"] * (3 - len(methods)))
            for index, key in enumerate(("combo_n1", "combo_n2", "combo_n3")):
                merged[key] = methods[index]
        pipeline_state["legacy_controls"] = self._copy_state(legacy_controls)
        merged["denoise_pipeline"] = pipeline_state
        return merged

    def _detail_state_with_global_denoise(self, detail_state, denoise_state):
        merged = self._copy_state(detail_state) or {}
        for key in self.DENOISE_CONTROL_STATE_KEYS:
            merged.pop(key, None)
        return merged

    def _store_control_state(self, spec, control_state):
        if spec is None:
            return
        spec.params["control_state"] = self._copy_state(control_state)

    def _seed_control_state_for_spec(self, spec):
        if spec is None:
            return
        self._assign_scope_to_spec(spec)
        control_state = self._capture_control_state()
        self._store_control_state(spec, control_state)
        self._seed_time_interval_for_spec(spec)

        self._inherit_enhancement_state(spec)

    def _persist_home_page_state(self, spec):
        if spec is None:
            return
        spec.params["clip_ranges"] = self._copy_state(self.clip_ranges)
        spec.params["home_slice_info"] = self._copy_state(self.home_slice_info)
        spec.params["precise_logical_bounds"] = self._copy_state(self.precise_logical_bounds)
        spec.params["last_synced_slice_texts"] = self._copy_state(self.last_synced_slice_texts)

    def _restore_home_page_state(self, spec):
        params = spec.params if spec is not None else {}
        self.clip_ranges = self._copy_state(params.get("clip_ranges"))
        self.home_slice_info = self._copy_state(params.get("home_slice_info"))
        self.precise_logical_bounds = self._copy_state(params.get("precise_logical_bounds"))
        self.last_synced_slice_texts = self._copy_state(params.get("last_synced_slice_texts"))

    def _persist_page_specific_state(self, spec):
        if spec is None:
            return
        if spec.page_kind == "home":
            self._persist_home_page_state(spec)
        elif spec.page_kind in {"axis_integral", "axis_integral_crop"}:
            self._persist_axis_integral_page_state(spec)
        elif spec.page_kind == "second_derivative":
            self._persist_second_derivative_page_state(spec)

    def _persist_page_ui_state(self, spec=None):
        owner_spec = self._control_state_owner(spec)
        if owner_spec is None:
            return
        self._persist_time_interval_state(owner_spec)
        self._store_control_state(owner_spec, self._capture_control_state())
        self._persist_page_specific_state(owner_spec)
        session = self._plugin_session()
        if session is not None:
            session.store_page_state(owner_spec)

    def _sync_denoise_execution_state_after_restore(self):
        if self.original_raw_data is None:
            state = "idle"
        elif self.__dict__.get("_pending_denoise_signature") is not None:
            state = "running"
        else:
            methods = self._normalize_denoise_methods(
                self.page_render.get_denoise_settings()
            )
            signature = self._denoise_signature(methods)
            state = "applied" if signature == self.shared_denoise_signature else "pending"
        self.page_render.set_denoise_execution_state(state)

    def _restore_page_ui_state(self, spec):
        owner_spec = self._control_state_owner(spec)
        if owner_spec is None:
            return

        overlay = getattr(self, "canvas_tool_overlay", None)
        if overlay is not None:
            overlay.close_rotation_panel(commit=False)
        self._ensure_page_display_state(owner_spec)
        global_denoise_state = self._capture_global_denoise_control_state()
        control_state = self._copy_state(owner_spec.params.get("control_state"))
        if control_state is None:
            control_state = self._capture_control_state()
            self._store_control_state(owner_spec, control_state)

        self._syncing_controls = True
        try:
            if owner_spec.page_kind == "home":
                self._restore_home_page_state(owner_spec)

            # 插件参数按页面各存一份，切页不会互相覆盖。
            session = self._plugin_session()
            if session is not None:
                session.restore_page_state(owner_spec)

            self.timeline_bar.restore_state(control_state.get("image"), block_signals=True)
            self.rotation_angle = self.timeline_bar.get_rotation_angle()
            self.page_render.restore_state(
                self._render_state_with_global_denoise(
                    control_state.get("render"),
                    global_denoise_state,
                ),
                block_signals=True,
            )
            self._restore_enhancement_style()
            self.page_control_blank.restore_state(
                self._detail_state_with_global_denoise(
                    control_state.get("denoise_detail"),
                    global_denoise_state,
                ),
                block_signals=True,
            )

            if self._preserve_control_tab_on_next_page_sync:
                tab_index = int(self.page_container.currentIndex())
            else:
                tab_index = int(control_state.get("active_control_tab", self.page_container.currentIndex()))
            tab_index = max(0, min(self.page_container.count() - 1, tab_index))
            self._select_control_page(tab_index)
        finally:
            self._syncing_controls = False
        self._sync_denoise_execution_state_after_restore()

    def _persist_axis_integral_page_state(self, spec=None):
        target_spec = spec or self.left_workspace.current_spec()
        if target_spec is None or target_spec.page_kind not in {"axis_integral", "axis_integral_crop"}:
            return

        self._persist_axis_interval_state(target_spec)

    def _persist_second_derivative_page_state(self, spec=None):
        target_spec = spec or self.left_workspace.current_spec()
        if (
            target_spec is None
            or target_spec.page_kind != "second_derivative"
            or target_spec.params.get("source_view") != "2d"
        ):
            return
        # 二阶导直接复用同一个区间模型，派生键名由 _persist_axis_interval_state
        # 按来源页类型选择（slice_index / integral_*）。
        self._persist_axis_interval_state(target_spec)

    def _seed_axis_interval_params(self, spec, *, axis_index, low, up, mid, locked=False):
        """把整数索引范围写成新页面的物理区间参数。"""
        coords = self._coords_for_axis(axis_index)
        if coords.size == 0 or spec is None:
            return
        axis_max = int(coords.size - 1)
        low = int(np.clip(int(low), 0, axis_max))
        up = int(np.clip(int(up), 0, axis_max))
        if low > up:
            low, up = up, low
        mid = int(np.clip(int(mid), low, up))
        key = AnalyzerCore.AXIS_INDEX_MAP.get(int(axis_index), "X")
        interval = AxisInterval.from_indices(
            coords, low, up, locked=bool(locked), axis_key=key
        )
        if interval is None:
            return
        spec.params["axis_interval"] = interval.as_dict()
        spec.params["low"] = int(low)
        spec.params["up"] = int(up)
        spec.params["mid"] = int(mid)

    def flush_render_levels_refresh(self):
        if self._syncing_controls:
            return
        path_controller = self.__dict__.get("path_slice_controller")
        if path_controller is not None and path_controller.handle_levels_commit():
            return
        local = self._commit_enhancement_controls(apply_all=True)
        self.request_refresh(
            RefreshCause.DISPLAY_MAPPING if local else RefreshCause.TRANSFER_FUNCTION,
            RenderQuality.EXACT,
            immediate=True,
        )

    def schedule_render_levels_refresh(self, _value):
        if self._syncing_controls:
            return
        path_controller = self.__dict__.get("path_slice_controller")
        if path_controller is not None and path_controller.handle_levels_schedule():
            return
        local = self._commit_enhancement_controls(apply_all=True)
        self.request_refresh(RefreshCause.DISPLAY_MAPPING if local else RefreshCause.TRANSFER_FUNCTION, interactive=True)

    def on_time_slider_changed(self, value):
        if self._syncing_controls or self.core.raw_data is None:
            return
        # 待播过渡 / 迁移绑定的是旧帧的来源数据：换帧时丢掉。
        self._pending_volume_transition = None
        self._pending_volume_migration = None
        self._persist_time_interval_state()
        self.request_refresh(RefreshCause.DATA_SOURCE, interactive=True)

    def on_toggle_color_lock(self, checked):
        """全局冻结/恢复背景与全部增强区域各自的强度归一化范围。"""
        if self._syncing_controls:
            return
        if checked:
            if not VisualEngine.lock_data_range():
                # 还没有任何渲染结果可捕获，还原开关状态。
                self._restore_color_lock_button(False)
                self._update_color_lock_button_style()
                self._show_message(
                    "无法锁定强度范围",
                    "请先加载数据并完成一次渲染，再锁定当前强度范围。",
                    QMessageBox.Information,
                )
                return
            self._set_all_regions_locked(True)
        else:
            VisualEngine.unlock_data_range()
            self._set_all_regions_locked(False)
        self._update_color_lock_button_style()
        if self.core.raw_data is not None:
            self.request_refresh(
                RefreshCause.DISPLAY_MAPPING if self._enhancement_state() else RefreshCause.TRANSFER_FUNCTION,
                RenderQuality.EXACT,
                immediate=True,
            )

    def _update_color_lock_button_style(self):
        """按锁定状态切换显示对象行中锁定按钮的配色。"""
        page = getattr(self, "page_render", None)
        btn = getattr(page, "btn_lock", None) if page is not None else None
        if btn is None:
            return
        theme.style_push_button(btn, "primary" if btn.isChecked() else "secondary")

    def flush_time_slider_refresh(self):
        if self._syncing_controls or self.core.raw_data is None:
            return
        self.request_refresh(RefreshCause.DATA_SOURCE, RenderQuality.EXACT, immediate=True)

    @staticmethod
    def _normalize_denoise_methods(methods):
        return [method for method in methods if method not in (None, "None")]

    def _get_spec_denoise_methods(self, _spec=None):
        # Denoising is a data-source transform, not page state.  All live
        # derived pages therefore resolve against the same applied pipeline.
        return self._normalize_denoise_methods(self.global_denoise_methods)

    @staticmethod
    def _denoise_signature(methods):
        return repr(methods)

    def _invalidate_denoise_dependents(self):
        self._rotation_cache.clear()
        self._computed_volume_cache.clear()
        local_crop_cache = self.__dict__.get("_local_crop_denoise_cache")
        if local_crop_cache is not None:
            local_crop_cache.clear()
        self._second_derivative_volume_cache = None
        self._clear_axis_prefix_cache()

    def _invalidate_scope_render_state(self):
        """Drop geometry/texture state without releasing immutable source data."""
        self._invalidate_denoise_dependents()
        self.current_render_context = None
        try:
            self._restore_volume_opacity_if_dimmed()
        except Exception:
            pass
        try:
            self._clear_interactive_box()
        except Exception:
            pass
        session = getattr(self, "volume_session", None)
        if session is not None:
            session.clear(render=False)

    def _validate_denoise_for_descriptor(self, methods, descriptor):
        if descriptor is None:
            return
        from bandscope.processing.denoise_engines import DenoiseEngines

        for method_spec in self._normalize_denoise_methods(methods):
            method_name = method_spec
            params = {}
            try:
                method_name, params = DenoiseEngines._parse_method_spec(method_spec)
                DenoiseEngines.validate_method(
                    method_name,
                    params,
                    descriptor.compact_shape,
                )
            except ValueError as exc:
                context = f"{descriptor.label} · {method_name}"
                if isinstance(params, Mapping) and "level" in params:
                    context += f"（级别 {params['level']}）"
                raise ValueError(f"{context}: {exc}") from exc

    def _validate_denoise_for_scopes(self, methods, extra_descriptor=None):
        for descriptor in self._referenced_scope_descriptors(extra=extra_descriptor):
            self._validate_denoise_for_descriptor(methods, descriptor)

    def _build_denoise_job(self, descriptor, methods):
        return ComputeJob(
            "denoise_pipeline",
            {
                "data": descriptor.extract(self.original_raw_data),
                "methods": self._copy_state(methods),
            },
        )

    def _discard_roi_scope(
        self,
        scope_id,
        *,
        cancel_task,
        clear_cache,
        clear_pending,
    ):
        if not scope_id:
            return

        scope_id = str(scope_id)
        if cancel_task:
            self.refresh_coordinator.cancel_page(self._scope_denoise_page_id(scope_id))
        self.data_scopes.pop(scope_id, None)
        self._scope_committed_signatures.pop(scope_id, None)
        if clear_cache:
            self._scope_data_cache.clear()
        if clear_pending:
            self._pending_scope_denoise_keys = {
                key for key in self._pending_scope_denoise_keys if key[0] != scope_id
            }
            if self.__dict__.get("_pending_roi_scope_id") == scope_id:
                self._pending_roi_scope_id = None

    def _discard_unreferenced_roi_scopes(self):
        """Release ROI scopes that no live page references (e.g. closed crop pages)."""
        data_scopes = self.__dict__.get("data_scopes", {})
        if not data_scopes:
            return
        workspace = getattr(self, "left_workspace", None)
        referenced = set()
        if workspace is not None:
            for spec in getattr(workspace, "page_specs", {}).values():
                referenced.add(str(getattr(spec, "data_scope_id", self.FULL_SCOPE_ID)))
        for scope_id in list(data_scopes.keys()):
            if scope_id == self.FULL_SCOPE_ID:
                continue
            if scope_id not in referenced:
                self._discard_roi_scope(
                    scope_id,
                    cancel_task=True,
                    clear_cache=True,
                    clear_pending=True,
                )

    def _store_scope_denoise_result(self, scope_id, raw_data, signature):
        descriptor = self._scope_for_id(scope_id)
        if descriptor is None:
            raise ValueError(f"Unknown data scope: {scope_id}")
        shared = np.ascontiguousarray(raw_data, dtype=np.float32)
        if tuple(shared.shape) != descriptor.compact_shape:
            raise ValueError(
                f"Denoise result shape {shared.shape} does not match "
                f"{descriptor.label} shape {descriptor.compact_shape}."
            )
        shared.setflags(write=False)
        self._scope_data_cache.put(self._scope_cache_key(scope_id, signature), shared)
        if scope_id != self.FULL_SCOPE_ID and self.shared_denoised_raw_data is not None:
            full_signature = self._scope_committed_signatures.get(
                self.FULL_SCOPE_ID,
                signature,
            )
            full_cached = self._scope_data_cache.get(
                self._scope_cache_key(self.FULL_SCOPE_ID, full_signature)
            )
            if full_cached is None:
                self.shared_denoised_raw_data = None
        self._scope_committed_signatures[scope_id] = str(signature)
        if descriptor.is_full:
            self.shared_denoised_raw_data = shared
        return shared

    def _request_scope_denoise_if_needed(self, spec):
        if (getattr(spec, "params", None) or {}).get("local_crop_denoise"):
            return False
        methods = self._normalize_denoise_methods(self.global_denoise_methods)
        descriptor = self._scope_for_spec(spec)
        if not methods or descriptor is None:
            return False

        signature = self.shared_denoise_signature
        cache_key = self._scope_cache_key(descriptor.scope_id, signature)
        if self._scope_data_cache.get(cache_key) is not None:
            return False
        if descriptor.is_full and self.shared_denoised_raw_data is not None:
            return False

        pending_key = descriptor.scope_id, signature
        if pending_key in self._pending_scope_denoise_keys:
            return True
        self._pending_scope_denoise_keys.add(pending_key)

        page_id = self._scope_denoise_page_id(descriptor.scope_id)
        request = self.refresh_coordinator.make_request(
            page_id,
            RefreshCause.DENOISE,
            RenderQuality.EXACT,
            {
                "denoise_signature": signature,
                "source_id": id(self.original_raw_data),
                "scope_id": descriptor.scope_id,
                "lazy_scope": True,
            },
        )
        job = self._build_denoise_job(descriptor, methods)

        def work():
            result = self.backend_manager.execute(job)
            result.metadata["scope_id"] = descriptor.scope_id
            result.metadata["denoise_signature"] = signature
            return result

        self.refresh_coordinator.submit_compute(request, work)
        return True

    def _submit_roi_scope_commit(self, descriptor):
        methods = self._normalize_denoise_methods(self.global_denoise_methods)
        if not methods:
            return False
        signature = self.shared_denoise_signature
        previous_scope_id = self.__dict__.get("_pending_roi_scope_id")
        if previous_scope_id and previous_scope_id != descriptor.scope_id:
            self._discard_roi_scope(
                previous_scope_id,
                cancel_task=True,
                clear_cache=False,
                clear_pending=True,
            )
        self._pending_roi_scope_id = descriptor.scope_id
        pending_key = descriptor.scope_id, signature
        self._pending_scope_denoise_keys.add(pending_key)
        request = self.refresh_coordinator.make_request(
            self._scope_denoise_page_id(descriptor.scope_id),
            RefreshCause.DATA_SCOPE,
            RenderQuality.EXACT,
            {
                "denoise_signature": signature,
                "source_id": id(self.original_raw_data),
                "scope_id": descriptor.scope_id,
                "roi_commit": True,
            },
        )
        job = self._build_denoise_job(descriptor, methods)

        def work():
            result = self.backend_manager.execute(job)
            result.metadata["scope_id"] = descriptor.scope_id
            result.metadata["denoise_signature"] = signature
            return result

        self._render_exact_ready = False
        self._update_export_button_states()
        self.refresh_coordinator.submit_compute(request, work)
        return True

    def _commit_shared_denoise(self, methods, raw_data, signature=None, scope_id=None):
        normalized_methods = self._normalize_denoise_methods(methods)
        committed_signature = (
            str(signature)
            if signature is not None
            else self._denoise_signature(normalized_methods)
        )
        target_scope_id = str(scope_id or self.FULL_SCOPE_ID)

        self.global_denoise_methods = self._copy_state(normalized_methods)
        self.shared_denoise_signature = committed_signature
        if normalized_methods:
            self._store_scope_denoise_result(
                target_scope_id,
                raw_data,
                committed_signature,
            )
        else:
            self._scope_data_cache.clear()
            self.shared_denoised_raw_data = None
            for descriptor in self.data_scopes.values():
                self._scope_committed_signatures[descriptor.scope_id] = committed_signature

        self.shared_denoise_version += 1
        self._pending_denoise_methods = None
        self._pending_denoise_signature = None
        self._pending_denoise_scope_id = None
        self._invalidate_denoise_dependents()

        # Remove legacy page-local copies so newly persisted page state cannot
        # accidentally resurrect the old per-page behavior.
        workspace = getattr(self, "left_workspace", None)
        if workspace is not None:
            for page_spec in workspace.page_specs.values():
                page_spec.params.pop("denoise_methods", None)

    @staticmethod
    def _get_axis_integrated_data_from_raw(data_3d, axis_index, low_idx, up_idx):
        axis_index = int(axis_index)
        descriptor = scoped_descriptor_from_array(data_3d)
        if descriptor is not None and not descriptor.is_full:
            local_range = descriptor.local_range(axis_index, low_idx, up_idx)
            remaining_axes = [axis for axis in range(3) if axis != axis_index]
            full_result_shape = tuple(descriptor.full_shape[axis] for axis in remaining_axes)
            result = np.zeros(full_result_shape, dtype=np.float32)
            if local_range is None:
                return result

            low, up = local_range
            compact_slices = [slice(None)] * 3
            compact_slices[axis_index] = slice(low, up + 1)
            compact_result = np.sum(
                np.asarray(data_3d)[tuple(compact_slices)],
                axis=axis_index,
                dtype=np.float32,
            )
            output_slices = tuple(descriptor.spatial_slices[axis] for axis in remaining_axes)
            result[output_slices] = compact_result
            return result

        low = max(0, int(low_idx))
        up = min(data_3d.shape[axis_index] - 1, int(up_idx))
        if low > up:
            low, up = up, low

        if axis_index == 0:
            return np.sum(data_3d[low:up + 1, :, :], axis=0)
        if axis_index == 1:
            return np.sum(data_3d[:, low:up + 1, :], axis=1)
        return np.sum(data_3d[:, :, low:up + 1], axis=2)

    @staticmethod
    def _embed_scoped_axis_result(compact_result, descriptor, axis_index):
        remaining_axes = [axis for axis in range(3) if axis != int(axis_index)]
        full_shape = tuple(descriptor.full_shape[axis] for axis in remaining_axes)
        output = np.zeros(full_shape, dtype=np.asarray(compact_result).dtype)
        output_slices = tuple(descriptor.spatial_slices[axis] for axis in remaining_axes)
        output[output_slices] = compact_result
        return output

    @staticmethod
    def _scoped_axis_sum_4d(raw_data, axis_index, low, up):
        descriptor = raw_data.descriptor
        local_range = descriptor.local_range(axis_index, low, up)
        remaining_axes = [axis for axis in range(3) if axis != int(axis_index)]
        output_shape = tuple(descriptor.compact_spatial_shape[axis] for axis in remaining_axes)
        output_shape += (descriptor.full_shape[3],)
        if local_range is None:
            return np.zeros(output_shape, dtype=np.float32)
        slices = [slice(None)] * 4
        slices[int(axis_index)] = slice(local_range[0], local_range[1] + 1)
        return np.sum(
            raw_data.values[tuple(slices)],
            axis=int(axis_index),
            dtype=np.float32,
        )

    @staticmethod
    def _raw_data_identity(raw_data):
        if isinstance(raw_data, ScopedDataVolume):
            scope_id = raw_data.scope_id
            source = np.asarray(raw_data.values)
        else:
            scope_id = My3DAnalyzer.FULL_SCOPE_ID
            source = np.asarray(raw_data)
        pointer = int(source.__array_interface__["data"][0]) if source.size else 0
        return (
            scope_id,
            pointer,
            tuple(int(size) for size in source.shape),
            tuple(int(stride) for stride in source.strides),
            source.dtype.str,
        )

    def _clear_axis_prefix_cache(self, page_id=None):
        cache = self._axis_prefix_cache
        if cache is None:
            return
        if page_id is None or cache.get("page_id") == page_id:
            self._axis_prefix_cache = None

    def _axis_prefix_cache_key(self, spec, params, raw_data):
        time_key = self._time_indices_for_spec(spec)

        return (
            spec.page_id,
            int(getattr(self, "shared_denoise_version", 0)),
            self._denoise_signature(self._get_spec_denoise_methods(spec)),
            time_key,
            round(float(self.rotation_angle), 2),
            repr(spec.params.get("source_3d")),
            int(params["axis_index"]),
            tuple(int(size) for size in raw_data.shape),
            self._raw_data_identity(raw_data),
        )

    def _get_cached_axis_range_sum(self, spec, raw_data, params):
        axis_index = int(params["axis_index"])
        cache_key = self._axis_prefix_cache_key(spec, params, raw_data)
        cache = self._axis_prefix_cache
        source_context = self._get_3d_source_context_for_axis(spec, raw_data)
        if source_context is None:
            return None
        source_data = np.nan_to_num(
            np.asarray(source_context["data"], dtype=np.float64), nan=0.0,
            posinf=0.0, neginf=0.0,
        )
        descriptor = scoped_descriptor_from_array(source_context["data"])
        cache_valid = (
            cache is not None
            and cache.get("key") == cache_key
            and tuple(np.asarray(cache.get("prefix", ())).shape) == tuple(source_data.shape)
        )
        if not cache_valid:
            prefix = AnalyzerCore.build_axis_prefix_sum(source_data, axis_index)
            cache = {
                "key": cache_key,
                "page_id": spec.page_id,
                "axis_index": axis_index,
                "prefix": prefix,
            }
            self._axis_prefix_cache = cache

        low = int(params["low"])
        up = int(params["up"])
        if descriptor is not None and not descriptor.is_full:
            local_range = descriptor.local_range(axis_index, low, up)
            if local_range is None:
                remaining_axes = [axis for axis in range(3) if axis != axis_index]
                return np.zeros(
                    tuple(descriptor.full_shape[axis] for axis in remaining_axes),
                    dtype=np.float32,
                )
            compact_result = AnalyzerCore.range_sum_from_axis_prefix(
                cache["prefix"],
                axis_index,
                local_range[0],
                local_range[1],
            )
            return self._embed_scoped_axis_result(
                compact_result,
                descriptor,
                axis_index,
            )

        return AnalyzerCore.range_sum_from_axis_prefix(cache["prefix"], axis_index, low, up)

    def _rotation_cache_get(self, key):
        cached = self._rotation_cache.pop(key, None)
        if cached is not None:
            self._rotation_cache[key] = cached
        return cached

    def _rotation_cache_store(self, key, value):
        self._rotation_cache[key] = value
        while len(self._rotation_cache) > self.ROTATION_CACHE_LIMIT:
            oldest_key = next(iter(self._rotation_cache))
            self._rotation_cache.pop(oldest_key, None)

    @staticmethod
    def _restore_scoped_spatial(raw_data, value, angle):
        if (
            isinstance(raw_data, ScopedDataVolume)
            and not raw_data.descriptor.is_full
            and abs(float(angle)) < 1e-6
        ):
            descriptor = raw_data.descriptor
            source = np.asarray(value, dtype=np.float32)
            expected_shape = tuple(descriptor.compact_spatial_shape)
            full_shape = tuple(descriptor.full_shape[:3])
            if tuple(source.shape) == full_shape:
                # A stale full-domain cache entry must be reduced to the
                # descriptor's absolute ROI before it can carry ROI geometry.
                source = source[descriptor.spatial_slices]
            if tuple(source.shape) != expected_shape:
                raise ValueError(
                    f"{descriptor.label} 的三维结果尺寸为 {source.shape}，"
                    f"但紧凑 ROI 应为 {expected_shape}。"
                )
            return ScopedSpatialArray(source, descriptor)
        return value

    def _local_crop_denoise_source(self, spec, descriptor, methods):
        regions = (getattr(spec, "params", None) or {}).get("crop_regions") or ()
        if not regions or self.original_raw_data is None:
            if descriptor.is_full:
                return self.original_raw_data
            return ScopedDataVolume(descriptor, descriptor.extract(self.original_raw_data))

        first = regions[0]
        owner = str(getattr(spec, "_local_crop_cache_owner", spec.page_id))
        signature = self._denoise_signature(methods)
        cache_key = (
            self._source_cache_namespace(), owner, descriptor.scope_id,
            signature, repr(first),
        )
        full_shape = tuple(int(size) for size in self.original_raw_data.shape[:3])
        selected = selection_grid_mask(
            CropSelection.from_dict(first), self.original_coords, full_shape,
            rotation_angle=0.0,
        )
        if not descriptor.is_full:
            domain = np.zeros(full_shape, dtype=bool)
            domain[descriptor.spatial_slices] = True
            selected &= domain
        samples = np.where(selected)
        if not samples[0].size:
            if descriptor.is_full:
                return self.original_raw_data
            return ScopedDataVolume(descriptor, descriptor.extract(self.original_raw_data))
        bounds = tuple(
            int(value)
            for axis in samples
            for value in (axis.min(), axis.max())
        )
        slices = tuple(
            slice(bounds[2 * axis], bounds[2 * axis + 1] + 1)
            for axis in range(3)
        )
        def embed(values):
            if descriptor.is_full:
                output = np.zeros(self.original_raw_data.shape, dtype=np.float32)
                output[slices + (slice(None),)] = values
                return output
            output = np.zeros(descriptor.compact_shape, dtype=np.float32)
            local_slices = tuple(
                slice(
                    bounds[2 * axis] - descriptor.spatial_bounds[2 * axis],
                    bounds[2 * axis + 1] - descriptor.spatial_bounds[2 * axis] + 1,
                )
                for axis in range(3)
            )
            output[local_slices + (slice(None),)] = values
            return ScopedDataVolume(descriptor, output)

        cache = self.__dict__.get("_local_crop_denoise_cache")
        if cache is None:
            cache = ArrayLRUCache()
            self.__dict__["_local_crop_denoise_cache"] = cache
        cached = cache.get(cache_key)
        if cached is not None:
            return embed(cached)

        from bandscope.processing.denoise_engines import DenoiseEngines

        local = np.asarray(
            self.original_raw_data[slices + (slice(None),)], dtype=np.float32,
        )
        local = np.where(selected[slices][..., None], local, 0.0)
        cpu = getattr(getattr(self, "backend_manager", None), "cpu", None)
        processed = DenoiseEngines.apply_pipeline(
            local,
            methods,
            max_workers=getattr(cpu, "max_workers", None),
        )
        processed = np.ascontiguousarray(processed, dtype=np.float32)
        processed.setflags(write=False)
        cache.put(cache_key, processed)
        return embed(processed)

    def _get_display_state_for_spec(self, spec):
        if self.original_raw_data is None or self.original_coords is None:
            return None, None

        descriptor = self._scope_for_spec(spec)
        if descriptor is None:
            return None, None
        params = getattr(spec, "params", None) or {}
        methods = self._normalize_denoise_methods(self.global_denoise_methods)
        if params.get("local_crop_denoise") and methods:
            raw_data = self._local_crop_denoise_source(spec, descriptor, methods)
        else:
            values = self._scope_values(descriptor)
            if values is None:
                return None, None
            if descriptor.is_full:
                raw_data = values
            else:
                raw_data = ScopedDataVolume(descriptor, values)

        coords = self._clone_coords(self.original_coords)
        return raw_data, coords

    def _refresh_core_display_state(self):
        if self.base_raw_data is None or self.base_coords is None:
            return

        display_coords = self._clone_coords(self.base_coords)

        self.core.raw_data = self.base_raw_data
        self.core.coords = display_coords

    def _get_full_logical_bounds(self):
        shape = self._full_domain_spatial_shape()
        if shape is None:
            return None

        return [
            0.0,
            max(shape[0] - 1, 0),
            0.0,
            max(shape[1] - 1, 0),
            0.0,
            max(shape[2] - 1, 0),
        ]

    @staticmethod
    def _logical_bounds_to_texts(logical_bounds):
        labels = ["X轴下限", "X轴上限", "Y轴下限", "Y轴上限", "Z轴下限", "Z轴上限"]
        return {label: str(logical_bounds[idx]) for idx, label in enumerate(labels)}

    def _crop_box_overlay_renderer(self):
        plotter = getattr(self, "plotter", None)
        render_window = getattr(plotter, "ren_win", None)
        main_renderer = getattr(plotter, "renderer", None)
        if render_window is None or main_renderer is None:
            return None
        renderer = self._crop_box_renderer
        if renderer is not None:
            # 叠加渲染器按视图持有：不在当前渲染窗口上（复用池接手）就重建，
            # 否则盒框会画在别的视图里、跟着那台相机转。
            try:
                attached = bool(render_window.HasRenderer(renderer))
            except Exception:
                attached = False
            if not attached:
                self._crop_box_label_actors.clear()
                renderer = None
        if renderer is None:
            renderer = vtk.vtkRenderer()
            renderer.SetLayer(max(1, main_renderer.GetLayer() + 1))
            renderer.SetInteractive(True)
            render_window.AddRenderer(renderer)
            self._crop_box_renderer = renderer
        renderer.SetActiveCamera(main_renderer.GetActiveCamera())
        renderer.SetViewport(*main_renderer.GetViewport())
        return renderer

    def _remove_crop_box_label(self, selection_id):
        labels = self._crop_box_label_actors
        actor = labels.pop(selection_id, None)
        renderer = getattr(self, "_crop_box_renderer", None)
        if actor is not None and renderer is not None:
            renderer.RemoveActor(actor)

    def _sync_crop_box_label(self, selection_id, bounds):
        """三维盒框标号：裁剪草稿无标号；框选盒框用自定义名称或 Z{编号}。"""
        if selection_id == CROP_BOX_KEY:
            self._remove_crop_box_label(selection_id)
            return
        renderer = self._crop_box_overlay_renderer()
        if renderer is None:
            return
        labels = self._crop_box_label_actors
        actor = labels.get(selection_id)
        if actor is None:
            actor = vtk.vtkBillboardTextActor3D()
            text_property = actor.GetTextProperty()
            text_property.SetFontSize(18)
            text_property.BoldOn()
            font_file = _cjk_font_file()
            font_family = getattr(vtk, "VTK_FONT_FILE", None)
            if font_file and font_family is not None:
                # 默认字体画不出中文 / 希腊字母：换成系统自带的 TrueType 字体。
                text_property.SetFontFamily(font_family)
                text_property.SetFontFile(font_file)
            color = theme.accent_qcolor()
            text_property.SetColor(color.redF(), color.greenF(), color.blueF())
            renderer.AddActor(actor)
            labels[selection_id] = actor
        controller = self.__dict__.get("selection_controller")
        selection_label = getattr(controller, "selection_label", None)
        label = selection_label(selection_id) if callable(selection_label) else f"Z{selection_id}"
        actor.SetInput(str(label))
        padding = max(
            (float(bounds[index + 1]) - float(bounds[index])) for index in (0, 2, 4)
        ) * 0.03
        actor.SetPosition(
            float(bounds[1]) + padding,
            float(bounds[3]) + padding,
            float(bounds[5]) + padding,
        )

    def _rebuild_interactive_box(self, logical_bounds=None):
        if not self._can_show_interactive_box():
            return

        selections = [(key, selection) for key, selection, _label in self._visible_box_entries()
                      if selection is not None and selection.view == "3d"]
        widgets = self._crop_box_widgets
        signatures = self._crop_box_signatures
        syncing = self._crop_box_syncing_ids
        widget_ids = self._crop_box_widget_ids
        wanted = {selection_id for selection_id, _selection in selections}
        labels = self._crop_box_label_actors
        for selection_id in list(set(widgets) | set(labels)):
            if selection_id not in wanted:
                self._remove_crop_box_widget(selection_id)

        active_id = self._active_box_key()
        for selection_id, selection in selections:
            bounds = (logical_bounds if logical_bounds is not None and selection_id == active_id
                      else self._crop_logical_bounds(selection))
            box_bounds = self._get_render_bounds_for_box(bounds)
            if box_bounds is None:
                continue
            signature = tuple(round(float(value), 5) for value in box_bounds)
            box_widget = widgets.get(selection_id)
            if box_widget is not None and signature == signatures.get(selection_id):
                # 几何没变也要刷新标号：改名后文字要立刻变。
                self._sync_crop_box_label(selection_id, box_bounds)
                continue
            syncing.add(selection_id)
            try:
                if box_widget is None:
                    box_widget = self.plotter.add_box_widget(
                        callback=lambda poly, sid=selection_id: self._on_crop_box_callback(sid, poly),
                        bounds=box_bounds,
                        factor=1.0,
                        color=theme.ACCENT,
                        rotation_enabled=False,
                    )
                    overlay_renderer = self._crop_box_overlay_renderer()
                    if overlay_renderer is not None:
                        box_widget.Off()
                        box_widget.SetCurrentRenderer(overlay_renderer)
                        box_widget.On()
                    widgets[selection_id] = box_widget
                    widget_ids[id(box_widget)] = selection_id
                    box_widget.AddObserver("InteractionEvent", self._on_box_interaction_start)
                    box_widget.AddObserver("EndInteractionEvent", self._on_box_interaction_end)
                else:
                    box_widget.PlaceWidget(box_bounds)
                self._sync_crop_box_label(selection_id, box_bounds)
                signatures[selection_id] = signature
            finally:
                syncing.discard(selection_id)

        self._crop_box_widget = widgets.get(active_id)
        if self._crop_box_widget is None and len(widgets) == 1:
            only_id = next(iter(widgets))
            self._crop_box_widget = widgets[only_id]
            self._box_bounds_signature = signatures.get(only_id)
        else:
            self._box_bounds_signature = signatures.get(active_id)
        if widgets:
            self._dim_current_volume()
        else:
            self._restore_volume_opacity_if_dimmed()

    def _on_crop_box_callback(self, selection_id, poly):
        if selection_id in self._crop_box_syncing_ids:
            return
        bounds = tuple(poly.bounds)
        # 左键轻点刚由事件过滤器定过活动盒框：VTK 自己选中的手柄可能属于另一个盒框
        # （嵌套盒框的手柄会重合），松手回调只同步几何，不再改活动盒框。
        if time.monotonic() < self.__dict__.get("_box_click_settled_until", 0.0):
            self._sync_crop_box_label(selection_id, bounds)
            self._crop_box_signatures[selection_id] = tuple(
                round(float(value), 5) for value in bounds
            )
            self._sync_slice_edits_from_render_bounds(bounds, selection_id=selection_id)
            return
        if not self._activate_crop_selection(selection_id):
            return
        self._sync_crop_box_label(selection_id, bounds)
        self._crop_box_signatures[selection_id] = tuple(
            round(float(value), 5) for value in bounds
        )
        self._sync_slice_edits_from_render_bounds(bounds, selection_id=selection_id)

    def _remove_crop_box_widget(self, selection_id):
        widgets = self._crop_box_widgets
        widget = widgets.pop(selection_id, None)
        if widget is not None:
            widget.Off()
            # 按 id 逐个摘除：clear_box_widgets() 会连同这个视图里的增强盒一起清掉。
            box_widgets = getattr(self.plotter, "box_widgets", ())
            if widget in box_widgets:
                box_widgets.remove(widget)
            self._crop_box_widget_ids.pop(id(widget), None)
        self._crop_box_signatures.pop(selection_id, None)
        self._remove_crop_box_label(selection_id)

    def _clear_interactive_box(self):
        widgets = self._crop_box_widgets
        legacy_widget = self._crop_box_widget
        if legacy_widget is not None and legacy_widget not in widgets.values():
            widgets[self._active_box_key() or 0] = legacy_widget
        # 只摘这个视图自己的盒框：clear_box_widgets() 会连增强盒一起清掉。
        for selection_id in list(widgets):
            self._remove_crop_box_widget(selection_id)
        for selection_id in list(self._crop_box_label_actors):
            self._remove_crop_box_label(selection_id)
        self._crop_box_widget = None
        self._box_bounds_signature = None

    def _crop_box_selection_at_event(self, watched, event):
        plotter = getattr(self, "plotter", None)
        context = self.__dict__.get("current_render_context")
        if (
            plotter is None
            or watched not in (plotter, getattr(plotter, "interactor", None))
            or not context
            or context.get("view") != "3d"
            or event is None
        ):
            return None
        event_type = event.type()
        if event_type == QEvent.MouseButtonRelease:
            if event.button() != Qt.LeftButton:
                return None
        elif event_type == QEvent.MouseButtonPress:
            if event.button() != Qt.RightButton:
                return None
        elif event_type == QEvent.ContextMenu:
            reason = getattr(event, "reason", None)
            if callable(reason) and reason() != QContextMenuEvent.Mouse:
                return None
        else:
            return None

        try:
            position = event.pos()
            if watched is not plotter and hasattr(watched, "mapTo"):
                position = watched.mapTo(plotter, position)
            ratio_getter = getattr(plotter, "devicePixelRatioF", None)
            pixel_ratio = float(ratio_getter()) if callable(ratio_getter) else 1.0
            cursor_x = float(position.x()) * pixel_ratio
            cursor_y = float(plotter.height() - position.y() - 1) * pixel_ratio
        except (AttributeError, TypeError, ValueError):
            return None

        # 三级判定：手柄 -> 12 条棱边 -> 盒体射线；先命中哪一级就用哪一级。同一级里距离
        # 最近的优先；距离相差不超过两个像素视为重合（嵌套盒框的中心手柄会重合），
        # 这时取体积最小的盒框。
        tie_px = 2.0 * pixel_ratio
        handle_hits = []
        edge_hits = []
        body_hit = None
        widgets = getattr(self, "_crop_box_widgets", None) or {}
        for selection_id, widget in widgets.items():
            try:
                poly = vtk.vtkPolyData()
                returned = widget.GetPolyData(poly)
                if hasattr(returned, "GetPoints"):
                    poly = returned
                points = poly.GetPoints()
                if points is None:
                    continue
                current_renderer = getattr(widget, "GetCurrentRenderer", None)
                renderer = current_renderer() if callable(current_renderer) else None
                if renderer is None:
                    renderer = getattr(self, "_crop_box_renderer", None) or getattr(plotter, "renderer", None)
                if renderer is None:
                    continue
                corners = [points.GetPoint(i) for i in range(min(8, points.GetNumberOfPoints()))]
                if len(corners) < 8:
                    continue
                box_bounds = (
                    min(c[0] for c in corners), max(c[0] for c in corners),
                    min(c[1] for c in corners), max(c[1] for c in corners),
                    min(c[2] for c in corners), max(c[2] for c in corners),
                )
                volume = (
                    (box_bounds[1] - box_bounds[0])
                    * (box_bounds[3] - box_bounds[2])
                    * (box_bounds[5] - box_bounds[4])
                )
                for point_index in range(8, min(15, points.GetNumberOfPoints())):
                    point = points.GetPoint(point_index)
                    renderer.SetWorldPoint(float(point[0]), float(point[1]), float(point[2]), 1.0)
                    renderer.WorldToDisplay()
                    display = renderer.GetDisplayPoint()
                    distance = float(np.hypot(display[0] - cursor_x, display[1] - cursor_y))
                    if distance <= self.CROP_BOX_HANDLE_GRAB_RADIUS * pixel_ratio:
                        handle_hits.append((distance, volume, selection_id))
                corners = [
                    (x, y, z)
                    for x in (box_bounds[0], box_bounds[1])
                    for y in (box_bounds[2], box_bounds[3])
                    for z in (box_bounds[4], box_bounds[5])
                ]
                for i, first in enumerate(corners):
                    for second in corners[i + 1:]:
                        if sum(1 for a, b in zip(first, second) if a != b) != 1:
                            continue
                        start = _world_to_display(renderer, first)
                        end = _world_to_display(renderer, second)
                        distance = _point_segment_distance(
                            cursor_x, cursor_y, start[0], start[1], end[0], end[1]
                        )
                        if distance <= self.CROP_BOX_HANDLE_GRAB_RADIUS * pixel_ratio:
                            edge_hits.append((distance, volume, selection_id))
                renderer.SetDisplayPoint(cursor_x, cursor_y, 0.0)
                renderer.DisplayToWorld()
                near = renderer.GetWorldPoint()
                renderer.SetDisplayPoint(cursor_x, cursor_y, 1.0)
                renderer.DisplayToWorld()
                far = renderer.GetWorldPoint()
                if near[3] and far[3]:
                    origin = np.asarray(near[:3], dtype=float) / float(near[3])
                    target = np.asarray(far[:3], dtype=float) / float(far[3])
                    entry = _ray_aabb_entry(origin, target - origin, box_bounds)
                    if entry is not None:
                        # 多个盒框重叠（默认第一个是整幅、后续内缩嵌套）：取体积最小的，
                        # 内层盒面才点得中；体积相同再取射线进入点最近的。
                        candidate = (volume, entry, selection_id)
                        if body_hit is None or candidate[:2] < body_hit[:2]:
                            body_hit = candidate
            except (AttributeError, IndexError, TypeError, ValueError):
                continue
        for hits in (handle_hits, edge_hits):
            picked = self._pick_box_hit(hits, tie_px)
            if picked is not None:
                return picked
        return body_hit[2] if body_hit is not None else None

    @staticmethod
    def _pick_box_hit(hits, tie_px):
        """同一级命中里选一个：距离最近的优先；距离相差不超过 tie_px 时取体积最小的。"""
        if not hits:
            return None
        nearest = min(hit[0] for hit in hits)
        tied = [hit for hit in hits if hit[0] <= nearest + tie_px]
        return min(tied, key=lambda hit: (hit[1], hit[0], hit[2]))[2]

    def _find_main_volume(self):
        renderer = getattr(self.plotter, "renderer", None)
        if renderer is None:
            return None
        volumes = renderer.GetVolumes()
        volumes.InitTraversal()
        for _ in range(volumes.GetNumberOfItems()):
            vol = volumes.GetNextItem()
            if isinstance(vol, vtk.vtkVolume):
                return vol
        return None

    def _on_box_interaction_start(self, obj, event):
        selection_id = self._crop_box_widget_ids.get(id(obj))
        if (selection_id is not None
                and selection_id not in self._crop_box_syncing_ids):
            self._activate_crop_selection(selection_id)
        if self._box_interacting:
            return
        self._dim_current_volume()
        self._box_interacting = True

    def _dim_current_volume(self):
        if self._orig_volume_opacity is not None:
            return
        vol = self._find_main_volume()
        if vol is None:
            return
        prop = vol.GetProperty()
        self._orig_volume_opacity = prop.GetScalarOpacity()
        lowered = vtk.vtkPiecewiseFunction()
        count = self._orig_volume_opacity.GetSize()
        for i in range(count):
            node = [0.0, 0.0, 0.0, 0.0]
            self._orig_volume_opacity.GetNodeValue(i, node)
            lowered.AddPoint(node[0], node[1] * 0.15, node[2], node[3])
        prop.SetScalarOpacity(lowered)

    def _on_box_interaction_end(self, obj, event):
        self._box_interacting = False

    def _restore_volume_opacity_if_dimmed(self):
        vol = self._find_main_volume()
        if vol is not None and self._orig_volume_opacity is not None:
            vol.GetProperty().SetScalarOpacity(self._orig_volume_opacity)
        self._orig_volume_opacity = None
        self._box_interacting = False

    def _get_display_levels(self):
        return tuple(self._enhancement_background_style()["levels"])

    def _map_visual_flip_logical_bounds(self, bounds, shape):
        # The 3D E reversal is camera-driven.  Camera.Elevation(180) already
        # reverses the displayed vertical direction, so mirroring ROI/box
        # geometry here would apply the same transform twice.
        return bounds

    def _render_context_for_visual_flip(self, context):
        """标记 E 轴翻转的显示方向；不在数据层重排任何数组。

        翻转是画面镜像：图像/曲线与 E 轴刻度一起反向，翻转前后同一个 E 坐标
        仍对应同一份强度，数值导出与插件输入保持原始排列。
        """
        if not self.timeline_bar.switch_flip.isChecked() or context is None:
            return context

        view = context.get("view")
        render_context = dict(context)
        if view == "2d":
            slice_info = dict(render_context["slice_info"])
            slice_info["display_e_flip"] = True
            render_context["slice_info"] = slice_info
            return render_context

        if view == "3d":
            # 3D 的镜像由相机完成：整场景（体数据与坐标轴标注）一起转 180°。
            # 坐标数组保持原样，否则标签会和体素错位。
            return render_context

        render_context["display_e_flip"] = True
        return render_context

    def _current_delay_text(self, t_index):
        delays = self.core.coords.get("delay")
        if delays is None or len(delays) == 0:
            return str(t_index)
        safe_index = min(max(int(t_index), 0), len(delays) - 1)
        return f"{float(delays[safe_index]):.3f}"

    def _scan_frame_description(self, frame_index):
        assignment = getattr(self.__dict__.get("core"), "axis_assignment", None)
        if assignment is None or not assignment.has_scan:
            return self._current_delay_text(frame_index)
        source = (getattr(self.core, "coord_sources", {}) or {}).get("delay", "index")
        if source == "index":
            return f"{assignment.display_scan_name}（索引） {int(frame_index)}"
        unit = resolve_axis_unit(
            "delay" if assignment.is_time else "scan",
            (getattr(self.core, "coord_units", {}) or {}).get("delay"),
        )
        value = self._current_delay_text(frame_index)
        return f"{assignment.display_scan_name} {value} {unit}".rstrip()

    def _scan_interval_description(self, low, up):
        assignment = getattr(self.__dict__.get("core"), "axis_assignment", None)
        low, up = sorted((int(low), int(up)))
        if assignment is None or assignment.is_time:
            delays = np.asarray(self.core.coords.get("delay") if self.core.coords.get("delay") is not None else [], dtype=np.float64)
            if delays.size <= up:
                return f"时间积分 {low}~{up}"
            if up > low:
                return f"时间积分 {low}~{up}（Delay {delays[low]:.4g}~{delays[up]:.4g}）"
            return f"帧 {low}（Delay {delays[low]:.4g}）"
        if up == low:
            return self._scan_frame_description(low)
        delays = np.asarray(self.core.coords.get("delay") if self.core.coords.get("delay") is not None else [], dtype=np.float64)
        unit = resolve_axis_unit("scan", (getattr(self.core, "coord_units", {}) or {}).get("delay"))
        values = f"{delays[low]:.4g}~{delays[up]:.4g}" if delays.size > up else f"{low}~{up}"
        return f"{assignment.display_scan_name}区间 {low}~{up}（{values} {unit}）".rstrip()

    def _scan_axis_spec(self, frame_index=None, *, spec=None, interval=None, interval_bounds=None):
        assignment = getattr(self.__dict__.get("core"), "axis_assignment", None)
        if assignment is None or not assignment.has_scan:
            return None
        from bandscope.extensions.api import ScanAxisSpec

        coords = np.asarray(
            self.core.coords.get("delay") if self.core.coords.get("delay") is not None else [],
            dtype=np.float64,
        ).reshape(-1)
        if not coords.size:
            return None
        interval_model = None
        if interval is None:
            spec = spec or self.left_workspace.current_spec()
            interval_model = self._time_interval_for_spec(spec)
            low, up = self._time_indices_for_spec(spec)
        else:
            low, up = sorted((int(interval[0]), int(interval[1])))
        low = int(np.clip(low, 0, coords.size - 1))
        up = int(np.clip(up, 0, coords.size - 1))
        if frame_index is None:
            frame_index = low
        frame_index = int(np.clip(frame_index, 0, coords.size - 1))
        if interval_bounds is None:
            interval_bounds = (
                (interval_model.low, interval_model.up)
                if interval_model is not None
                else tuple(sorted((coords[low], coords[up])))
            )
        values = coords.copy()
        values.setflags(write=False)
        return ScanAxisSpec(
            values=values,
            scan_type=str(assignment.scan_kind),
            name=str(assignment.display_scan_name),
            unit=resolve_axis_unit(
                "delay" if assignment.is_time else "scan",
                (getattr(self.core, "coord_units", {}) or {}).get("delay"),
            ),
            source=(getattr(self.core, "coord_sources", {}) or {}).get("delay", "index"),
            frame_index=frame_index,
            value=float(coords[frame_index]),
            interval=(float(interval_bounds[0]), float(interval_bounds[1])),
        )

    @staticmethod
    def _compute_axis_spacing(axis_values, fallback=0.01):
        values = np.asarray(axis_values, dtype=np.float64).flatten()
        if values.size < 2:
            return float(fallback)

        diffs = np.abs(np.diff(values))
        diffs = diffs[np.isfinite(diffs) & (diffs > 1e-12)]
        if diffs.size == 0:
            return float(fallback)

        return float(max(np.median(diffs), 1e-4))

    def _make_page_id(self):
        return uuid.uuid4().hex

    @staticmethod
    def _integral_length(low, up):
        low = int(low)
        up = int(up)
        return abs(up - low) + 1

    # ------------------------------------------------------------------
    # 页面标题
    # ------------------------------------------------------------------
    def _rename_page(self, page_id):
        """双击页眉或右键菜单进入的改名流程；取消/空白输入不改变原名。"""
        spec = self.left_workspace.page_by_id(page_id)
        if spec is None or spec.page_kind == "control_panel":
            return
        dialog = PageRenameDialog(self, spec.title)
        try:
            if dialog.exec_() != PageRenameDialog.Accepted:
                return
            title = str(dialog.page_title() or "").strip()
        finally:
            dialog.deleteLater()
        # 与树内改名共用一套提交逻辑：去空白、空名保持原名、重名自动编号。
        self.left_workspace.apply_page_rename(page_id, title)

    def _restore_home_page_title(self):
        """换数据后首页回到自动名字；其余页面在 ``reset_to_home`` 里关闭。"""
        workspace = self.__dict__.get("left_workspace")
        getter = getattr(workspace, "home_spec", None)
        home_spec = getter() if getter is not None else None
        if home_spec is not None and home_spec.title_overridden:
            workspace.set_page_title(
                home_spec.page_id, home_spec.auto_title or home_spec.title, auto=True
            )

    def _restore_page_auto_title(self, page_id):
        """恢复自动名称：用当前最新默认值，并重新执行去重规则。"""
        spec = self.left_workspace.page_by_id(page_id)
        if spec is None:
            return
        base = spec.auto_title if spec.auto_title is not None else spec.title
        self.left_workspace.set_page_title(
            page_id, self._make_unique_page_title(base, exclude_page_id=page_id), auto=True
        )

    def _apply_auto_page_title(self, spec, base_title):
        """自动命名：更新底层默认值；用户改过名时保留显示名。

        页面还没登记进工作区时（页面构造途中）只改内存里的默认名，去重与
        刷新留给随后的 ``_add_page`` / ``add_page`` 调用方。
        """
        if spec is None:
            return
        spec.auto_title = str(base_title)
        if spec.title_overridden:
            return
        workspace = self.__dict__.get("left_workspace")
        if spec.page_id in getattr(workspace, "page_specs", {}):
            workspace.set_page_title(
                spec.page_id,
                self._make_unique_page_title(spec.auto_title, exclude_page_id=spec.page_id),
                auto=True,
            )
        else:
            spec.title = spec.auto_title

    def on_result_page_updated(self, page_id):
        """改名等展示信息变更后同步状态栏与截图提示，不改页面身份与参数。"""
        spec = self.left_workspace.current_spec()
        if spec is not None and spec.page_id == page_id:
            self._update_statusbar()
            self._update_screenshot_tooltip()

    def _make_unique_page_title(self, base_title, exclude_page_id=None):
        # 去重规则只有一份（工作区也用它），树内改名与弹窗改名结果一致。
        specs = getattr(self.left_workspace, "page_specs", None)
        if specs is None:
            return str(base_title)
        return unique_title_among(
            (
                spec.title
                for page_id, spec in specs.items()
                if page_id != exclude_page_id
            ),
            base_title,
        )

    def _freeze_coord_metadata(self, spec, context):
        """把该页冻结的坐标来源／单位写进上下文：离线后仍用同一诚实轴标签。"""
        params = getattr(spec, "params", None) or {}
        for key in ("source_coord_sources", "source_coord_units"):
            value = params.get(key)
            if value is not None:
                context[key] = copy.deepcopy(value)
        return context

    def _curve_kind_for_spec(self, spec):
        if spec is None:
            return None
        if spec.page_kind in self.COMPARABLE_1D_PAGE_KINDS:
            return spec.page_kind
        if spec.page_kind == self.COMPARISON_PAGE_KIND:
            kind = spec.params.get("comparison_kind")
            if kind in self.COMPARABLE_1D_PAGE_KINDS:
                return kind
        return None

    @staticmethod
    def _normalize_curve_snapshot(snapshot):
        if not isinstance(snapshot, dict):
            return None

        try:
            x_data = np.asarray(snapshot.get("x_data"), dtype=np.float64).ravel()
            y_data = np.asarray(snapshot.get("y_data"), dtype=np.float64).ravel()
        except (TypeError, ValueError):
            return None
        if x_data.size == 0 or x_data.size != y_data.size:
            return None

        curve_kind = snapshot.get("curve_kind")
        title = str(snapshot.get("title") or snapshot.get("source_title") or "1D Curve")
        source_title = str(snapshot.get("source_title") or title)
        label = str(snapshot.get("label") or source_title)
        xlabel = str(snapshot.get("xlabel") or "")
        result = {
            "curve_kind": curve_kind,
            "curve_id": str(snapshot.get("curve_id") or ""),
            "title": title,
            "source_title": source_title,
            "label": label,
            "xlabel": xlabel,
            "x_data": x_data.astype(float).tolist(),
            "y_data": y_data.astype(float).tolist(),
        }
        if isinstance(snapshot.get("palette_slot"), (int, np.integer)):
            result["palette_slot"] = int(snapshot["palette_slot"])
        if isinstance(snapshot.get("is_base"), bool):
            result["is_base"] = snapshot["is_base"]
        if snapshot.get("x_axis_key"):
            result["x_axis_key"] = str(snapshot["x_axis_key"])
        if snapshot.get("recipe_id"):
            result["recipe_id"] = str(snapshot["recipe_id"])
        for key in ("provenance_error", "source_path"):
            if key in snapshot:
                result[key] = str(snapshot[key])
        return result

    def _curve_snapshot_from_context(self, spec, context, *, label=None):
        if spec is None or context is None or context.get("view") != "1d":
            return None

        curve_kind = self._curve_kind_for_spec(spec)
        if curve_kind not in self.COMPARABLE_1D_PAGE_KINDS:
            return None

        snapshot = self._normalize_curve_snapshot(
            {
                "curve_kind": curve_kind,
                "curve_id": "main",
                "title": context.get("title") or spec.title,
                "source_title": spec.title,
                "label": label or spec.title,
                "xlabel": context.get("xlabel") or "",
                "x_data": context.get("x_data"),
                "y_data": context.get("y_data"),
            }
        )
        if snapshot is not None:
            snapshot["curve_kind"] = curve_kind
            if getattr(self.core, "source_identity", None) is not None:
                self._persist_active_page_state()
                try:
                    snapshot["recipe_id"] = self._freeze_recipe_page(spec, verify_source=False)
                except (ValueError, OSError) as exc:
                    snapshot["provenance_error"] = str(exc)
                    snapshot["source_path"] = self.core.source_identity.path
        return snapshot

    def _current_single_curve_snapshot(self):
        spec = self.left_workspace.current_spec()
        if spec is None or spec.page_kind not in self.COMPARABLE_1D_PAGE_KINDS:
            return None

        context = self.current_render_context
        if context is None or context.get("view") != "1d":
            context = self._compute_render_context(spec)
        return self._curve_snapshot_from_context(spec, context)

    @staticmethod
    def _curve_x_data_matches(reference, candidate):
        ref_x = np.asarray(reference.get("x_data"), dtype=np.float64).ravel()
        candidate_x = np.asarray(candidate.get("x_data"), dtype=np.float64).ravel()
        return ref_x.size == candidate_x.size and np.allclose(ref_x, candidate_x, rtol=1e-6, atol=1e-8)

    def _current_curve_group_snapshot(self):
        spec = self.left_workspace.current_spec()
        kind = self._curve_kind_for_spec(spec)
        if spec is None or kind not in self.COMPARABLE_1D_PAGE_KINDS:
            return None

        if spec.page_kind == self.COMPARISON_PAGE_KIND:
            context = self._compute_render_context(spec)
            curves = context.get("curves", []) if context else []
            base_curve = self._normalize_curve_snapshot(curves[0] if curves else None)
            if base_curve is None:
                return None
            base_curve["curve_kind"] = kind
            overlay_curves = []
            for curve in curves[1:]:
                normalized = self._normalize_curve_snapshot(curve)
                if normalized is None:
                    continue
                normalized["curve_kind"] = kind
                overlay_curves.append(normalized)
            return kind, base_curve, overlay_curves

        base_curve = self._current_single_curve_snapshot()
        if base_curve is None:
            return None
        return kind, base_curve, []

    def _can_copy_current_curve(self):
        return self._current_single_curve_snapshot() is not None

    def _can_paste_curve_to_current_page(self, *, show_message=False):
        clipboard_curve = self._normalize_curve_snapshot(self.curve_clipboard)
        if clipboard_curve is None:
            if show_message:
                self._show_message("无法粘贴曲线", "没有可粘贴的 1D 曲线。", QMessageBox.Information)
            return False

        group = self._current_curve_group_snapshot()
        if group is None:
            if show_message:
                self._show_message("无法粘贴曲线", "当前页不是可比较的 1D 曲线结果页。", QMessageBox.Information)
            return False

        target_kind, base_curve, _ = group
        if clipboard_curve.get("curve_kind") != target_kind:
            if show_message:
                self._show_message("无法粘贴曲线", "只能粘贴同类型的 1D 曲线。", QMessageBox.Warning)
            return False

        if not self._curve_x_data_matches(base_curve, clipboard_curve):
            if show_message:
                self._show_message("无法粘贴曲线", "曲线横轴不匹配，无法粘贴比较。", QMessageBox.Warning)
            return False

        return True

    def _copy_current_curve_to_clipboard(self, *, show_message=False):
        snapshot = self._current_single_curve_snapshot()
        if snapshot is None:
            if show_message:
                self._show_message("无法复制曲线", "当前页没有可复制的单条 1D 曲线。", QMessageBox.Information)
            return False

        self.curve_clipboard = copy.deepcopy(snapshot)
        return True

    def _paste_curve_to_comparison_page(self, *, show_message=False):
        if not self._can_paste_curve_to_current_page(show_message=show_message):
            return False

        clipboard_curve = self._normalize_curve_snapshot(self.curve_clipboard)
        group = self._current_curve_group_snapshot()
        if clipboard_curve is None or group is None:
            return False

        target_kind, base_curve, overlay_curves = group
        clipboard_curve["curve_kind"] = target_kind
        # A paste is a new curve instance, even when its numerical source is identical.
        clipboard_curve["curve_id"] = uuid.uuid4().hex
        overlay_curves = [copy.deepcopy(curve) for curve in overlay_curves]
        overlay_curves.append(copy.deepcopy(clipboard_curve))

        current_spec = self.left_workspace.current_spec()
        base_title = base_curve.get("source_title") or base_curve.get("title") or "1D 曲线"
        spec = AnalysisPageSpec(
            page_id=self._make_page_id(),
            title=self._make_unique_page_title(f"比较 - {base_title}"),
            page_kind=self.COMPARISON_PAGE_KIND,
            source_module="data_process",
            source_page_id=current_spec.page_id if current_spec is not None else None,
            params={
                "comparison_kind": target_kind,
                "base_curve": copy.deepcopy(base_curve),
                "overlay_curves": overlay_curves,
            },
        )
        self._seed_control_state_for_spec(spec)
        self._publish_result_page(spec)
        return True

    @staticmethod
    def _log10_curve_y(y_data):
        values = np.asarray(y_data, dtype=np.float64)
        result = np.full(values.shape, np.nan, dtype=np.float64)
        positive = np.isfinite(values) & (values > 0)
        with np.errstate(divide="ignore", invalid="ignore"):
            result[positive] = np.log10(values[positive])
        return result

    def _apply_log_to_current_curves(self, *, show_message=True):
        spec = self.left_workspace.current_spec()
        context = self.current_render_context
        if context is None or context.get("view") not in {"1d", "1d_comparison"}:
            context = self._compute_render_context(spec)
        if spec is None or context is None or context.get("view") not in {"1d", "1d_comparison"}:
            if show_message:
                self._show_message("无法取对数", "当前页没有可用的 1D 曲线。", QMessageBox.Information)
            return False

        if context.get("view") == "1d_comparison":
            source_curves = []
            for curve in context.get("curves", []):
                normalized = self._normalize_curve_snapshot(curve)
                if normalized is not None:
                    source_curves.append(normalized)
        else:
            curve_kind = self._curve_kind_for_spec(spec)
            snapshot = self._normalize_curve_snapshot(
                {
                    "curve_kind": curve_kind,
                    "title": context.get("title") or spec.title,
                    "source_title": spec.title,
                    "label": spec.title,
                    "xlabel": context.get("xlabel") or "",
                    "x_axis_key": context.get("x_axis_key"),
                    "x_data": context.get("x_data"),
                    "y_data": context.get("y_data"),
                }
            )
            if snapshot is None:
                if show_message:
                    self._show_message("无法取对数", "当前页没有可用的 1D 曲线。", QMessageBox.Information)
                return False
            frozen_curve = self._normalize_curve_snapshot(spec.params.get("base_curve"))
            if frozen_curve is not None:
                snapshot["curve_id"] = frozen_curve.get("curve_id", "")
            if curve_kind is not None:
                snapshot["curve_kind"] = curve_kind
            source_curves = [snapshot]

        if not source_curves:
            if show_message:
                self._show_message("无法取对数", "当前页没有可用的 1D 曲线。", QMessageBox.Information)
            return False

        log_curves = []
        for curve in source_curves:
            log_y = self._log10_curve_y(curve["y_data"])
            if not np.any(np.isfinite(log_y)):
                if show_message:
                    self._show_message("无法取对数", "曲线没有正值数据，无法取对数。", QMessageBox.Warning)
                return False
            logged = copy.deepcopy(curve)
            logged["y_data"] = log_y.astype(float).tolist()
            log_curves.append(logged)

        base_curve = log_curves[0]
        base_title = base_curve.get("source_title") or base_curve.get("title") or "1D 曲线"
        log_params = {
            "log_base": "log10",
            "comparison_kind": self._curve_kind_for_spec(spec),
            "x_match_policy": spec.params.get(
                "x_match_policy", context.get("x_match_policy", "shared")
            ),
            "base_curve": copy.deepcopy(base_curve),
            "overlay_curves": [copy.deepcopy(curve) for curve in log_curves[1:]],
        }
        for key in (
            "curve_metadata",
            "source_scope_metadata",
            "source_rotation_angle",
            "source_coord_sources",
            "source_coord_units",
        ):
            if key in spec.params:
                log_params[key] = copy.deepcopy(spec.params[key])
        if spec.page_kind != self.LOG_1D_PAGE_KIND and self._edc_time_recomputable(spec):
            log_params[EDC_SOURCE_KEY] = copy.deepcopy(spec.params[EDC_SOURCE_KEY])
            if context.get("curve_metadata") is not None:
                log_params["curve_metadata"] = copy.deepcopy(context["curve_metadata"])
        new_spec = AnalysisPageSpec(
            page_id=self._make_page_id(),
            title=self._make_unique_page_title(f"log10 - {base_title}"),
            page_kind=self.LOG_1D_PAGE_KIND,
            source_module="data_process",
            source_page_id=spec.page_id,
            params=log_params,
        )
        self._seed_control_state_for_spec(new_spec)
        self._publish_result_page(new_spec)
        return True

    @property
    def agent_config(self):
        """Agent providers, limits and sessions, shared by the chat window and the settings page."""
        config = self.__dict__.get("_agent_config")
        if config is None:
            from bandscope.ui.agent_config import AgentConfig

            config = AgentConfig(self.settings, parent=self)
            self._agent_config = config
        return config

    @property
    def project_host(self):
        """Agent 窗口与插件管理共用的插件工程宿主；扩展不可用时为 None。"""
        if "_project_host" not in self.__dict__:
            host = None
            if self.__dict__.get("plugin_session") is not None:
                try:
                    from bandscope.app.agent_projects import ProjectHost

                    host = ProjectHost(self)
                except Exception:
                    host = None
            self._project_host = host
        return self._project_host

    def _continue_plugin_authoring(self, plugin_id):
        """插件管理「继续修改」：打开 Agent 窗口，切到插件制作并绑定该作品。"""
        self.open_agent()
        dialog = self.__dict__.get("agent_dialog")
        if dialog is not None and hasattr(dialog, "continue_authoring"):
            dialog.continue_authoring(plugin_id)

    def open_agent(self):
        from bandscope.ui.agent_dialog import AgentDialog

        if self.__dict__.get("agent_dialog") is None:
            self.agent_dialog = AgentDialog(self)
            from bandscope.ui.agent_pet import attach_state_mark

            attach_state_mark(self.btn_agent, self.agent_dialog)
        self.agent_dialog.refresh_sources()
        self.agent_dialog.showNormal()
        self.agent_dialog.raise_()
        self.agent_dialog.activateWindow()

    def open_settings(self):
        if self.settings_dialog is None:
            session = self.__dict__.get("plugin_session")
            plugin_panel = None
            if session is not None:
                from bandscope.extensions.plugin_dialog import PluginManagerPanel

                host = self.project_host
                plugin_panel = PluginManagerPanel(
                    self,
                    session,
                    catalog_client_provider=self.update_controller.create_catalog_client,
                    project_store=getattr(host, "store", None) if host is not None else None,
                    trial_manager=getattr(host, "trials", None) if host is not None else None,
                )
                self._plugin_panel = plugin_panel
                plugin_panel.continue_authoring_requested.connect(self._continue_plugin_authoring)
                # 更新源改变后，面板要丢弃旧源的在途结果并按新源重新取目录。
                self.update_controller.source_changed.connect(plugin_panel.on_source_changed)
            from bandscope.ui.agent_settings import AgentSettingsPanel

            agent_panel = AgentSettingsPanel(
                self.agent_config, lambda: self.__dict__.get("agent_dialog"))
            dialog = SettingsDialog(
                self.backend_manager,
                self.render_quality,
                self,
                plugin_panel=plugin_panel,
                update_panel=self.update_controller.create_settings_panel(),
                agent_panel=agent_panel,
            )
            self.settings_dialog = dialog
            dialog.backend_changed.connect(self.on_backend_mode_changed)
            dialog.quality_changed.connect(self.set_render_quality)
        self._update_plugin_button_state()
        self.settings_dialog.show()
        self.settings_dialog.raise_()
        self.settings_dialog.activateWindow()
        return self.settings_dialog

    def set_render_quality(self, quality):
        quality = resolved_render_quality(quality)
        if self.render_quality == quality:
            return
        self.render_quality = quality
        self.settings.setValue("rendering/quality", quality)
        if self.settings_dialog is not None:
            self.settings_dialog.set_quality(quality)
        if (self.current_render_context or {}).get("view") == "3d":
            self.request_refresh(RefreshCause.TRANSFER_FUNCTION, RenderQuality.EXACT, immediate=True)

    def _create_canvas_context_menu(self, owner, pos):
        global_pos = owner.mapToGlobal(pos)
        menu = QMenu(owner)
        menu.setStyleSheet(self.CONTEXT_MENU_STYLE)
        return menu, global_pos

    def _add_enhancement_region(self):
        self.canvas_tool_overlay.close_selection_panel()
        return super()._add_enhancement_region()

    def _show_curve_context_menu(self, pos):
        if self._crop_enabled():
            # 工具模式下右键不再呼出范围浮窗（改为左键轻点盒框）：只保留轴标题入口。
            self._band_context_target = None
            self._show_axis_title_menu(self.canvas_2d, self.canvas_2d.mapToGlobal(pos))
            return
        path_controller = self._path_slices()
        if path_controller is not None and path_controller.handle_context_menu(pos):
            return
        context = self.current_render_context
        show_curve_actions = (
            context is not None
            and context.get("view") in {"1d", "1d_comparison"}
        )

        can_copy = self._can_copy_current_curve() if show_curve_actions else False
        can_paste = self._can_paste_curve_to_current_page(show_message=False) if show_curve_actions else False

        menu, global_pos = self._create_canvas_context_menu(self.canvas_2d, pos)
        self._append_analysis_actions(menu)
        band_target = (self.__dict__.get("_band_context_target")
                       if context and context.get("view") == "2d" else None)
        if band_target is None and context and context.get("view") == "2d":
            # 某些平台先发菜单事件、后发 matplotlib 按下事件；按菜单坐标补一次。
            band_target = self._two_d_band_target_at_canvas_pos(pos)
        target = (getattr(self, "_enhancement_context_target", None)
                  if context and context.get("view") == "2d" and band_target is None else None)
        self._append_band_actions(menu, band_target)
        self._append_enhancement_actions(menu, target)
        self._append_axis_title_actions(menu, self.canvas_2d, global_pos)

        if can_copy or can_paste or show_curve_actions:
            menu.addSeparator()
        if can_copy:
            copy_action = menu.addAction("复制")
            copy_action.triggered.connect(lambda: self._copy_current_curve_to_clipboard(show_message=True))
        if can_paste:
            paste_action = menu.addAction("粘贴")
            paste_action.triggered.connect(lambda: self._paste_curve_to_comparison_page(show_message=True))
        if show_curve_actions:
            log_action = menu.addAction("取对数 (log10)")
            log_action.triggered.connect(lambda: self._apply_log_to_current_curves(show_message=True))
        try:
            menu.exec_(global_pos)
        finally:
            self._enhancement_context_target = None
            self._band_context_target = None

    def _show_main_context_menu(self, pos):
        if self._crop_enabled():
            self._band_context_target = None
            self._show_axis_title_menu(self.plotter, self.plotter.mapToGlobal(pos))
            return
        context = self.current_render_context
        band_target = (self.__dict__.get("_band_context_target")
                       if context and context.get("view") == "3d" else None)
        if band_target is None and context and context.get("view") == "3d":
            band_target = self._three_d_band_target_at_cursor()
        target = (getattr(self, "_enhancement_context_target", None)
                  if context and context.get("view") == "3d" and band_target is None else None)
        if target is None and band_target is None and context and context.get("view") == "3d":
            # 右键观察者未先到时再按当前光标补一次拾取，避免菜单漏掉删除入口。
            target = self._enhancement_box_region_at_cursor()
        menu, global_pos = self._create_canvas_context_menu(self.plotter, pos)
        self._append_analysis_actions(menu)
        self._append_band_actions(menu, band_target)
        self._append_enhancement_actions(menu, target)
        self._append_axis_title_actions(menu, self.plotter, global_pos)
        self._append_recipe_actions(menu)
        try:
            menu.exec_(global_pos)
        finally:
            self._enhancement_context_target = None
            self._band_context_target = None

    def _get_clip_slices(self, logical_bounds=None):
        shape = self._full_domain_spatial_shape()
        if shape is None:
            return None

        bounds = logical_bounds if logical_bounds is not None else self.clip_ranges
        if bounds is None:
            return None

        slices = []
        index_bounds = []

        for axis_idx in range(3):
            axis_max = max(shape[axis_idx] - 1, 0)
            low = float(bounds[axis_idx * 2])
            up = float(bounds[axis_idx * 2 + 1])
            low_idx = int(np.clip(np.floor(min(low, up)), 0, axis_max))
            up_idx = int(np.clip(np.ceil(max(low, up)), 0, axis_max))
            slices.append(slice(low_idx, up_idx + 1))
            index_bounds.extend([low_idx, up_idx])

        return tuple(slices), index_bounds

    def _create_message_box(self, title, text, icon=QMessageBox.Information, buttons=QMessageBox.Ok, default_button=QMessageBox.NoButton, escape_button=None):
        msg = QuickCloseMessageBox(self)
        msg.setWindowTitle(title)
        msg.setIcon(icon)
        msg.setText(text)
        msg.setStandardButtons(buttons)
        if default_button != QMessageBox.NoButton:
            msg.setDefaultButton(default_button)
        if escape_button is not None:
            msg.setEscapeButton(escape_button)
        return msg

    def _show_message(self, title, text, icon=QMessageBox.Information):
        """轻提示走非模态 Toast；Critical 仍保留模态对话框。"""
        manager = self.__dict__.get("toast_manager")
        if icon != QMessageBox.Critical and manager is not None:
            level = "warning" if icon == QMessageBox.Warning else "info"
            manager.show(text, level=level, title=title)
            return
        msg = self._create_message_box(title, text, icon, buttons=QMessageBox.Ok, default_button=QMessageBox.Ok, escape_button=QMessageBox.Ok)
        msg.exec_()

    @staticmethod
    def _sanitize_save_path(path, selected_filter=""):
        return tabular_export.sanitize_save_path(path, selected_filter)

    def _choose_export_path(self, title, default_name):
        filters = "MATLAB Files (*.mat);;NumPy Files (*.npz)"
        if getattr(self, "_export_allow_tabular", True):
            filters += ";;Text Files (*.txt);;CSV Files (*.csv)"
        path, selected_filter = QFileDialog.getSaveFileName(
            self,
            title,
            default_name,
            filters,
        )
        if not path:
            return ""
        return self._sanitize_save_path(path, selected_filter)

    # 零 Qt 的数据／表格写出已抽到 bandscope.exporting.tabular_export；
    # 这里保留原静态方法名做转发，既有调用与测试零破坏。
    @staticmethod
    def _save_dict_to_path(path, data_dict, *, primary_x_key=None):
        tabular_export.save_dict_to_path(path, data_dict, primary_x_key=primary_x_key)

    @staticmethod
    def _format_cell(value):
        return tabular_export.format_cell(value)

    @staticmethod
    def _format_comment_value(value):
        return tabular_export.format_comment_value(value)

    @staticmethod
    def _match_1d_axis(export_data, length, prefer, exclude=()):
        return tabular_export.match_1d_axis(export_data, length, prefer, exclude)

    @staticmethod
    def _find_tabular_primary(export_data):
        return tabular_export.find_tabular_primary(export_data)

    @staticmethod
    def _write_curve(path, export_data, curve, x_key, x_arr):
        tabular_export.write_curve(path, export_data, curve, x_key, x_arr)

    @staticmethod
    def _write_matrix(path, export_data, matrix, row_key, row_arr, col_key, col_arr):
        tabular_export.write_matrix(
            path, export_data, matrix, row_key, row_arr, col_key, col_arr
        )

    @staticmethod
    def _save_tabular_to_path(path, export_data, *, primary_x_key=None):
        tabular_export.save_tabular_to_path(path, export_data, primary_x_key=primary_x_key)

    def _scope_export_metadata(self, descriptor, coords):
        if descriptor is None or descriptor.is_full:
            return {
                "data_scope_id": np.asarray([self.FULL_SCOPE_ID]),
                "data_scope_label": np.asarray(["完整数据"]),
            }
        return {
            "data_scope_id": np.asarray([descriptor.scope_id]),
            "data_scope_label": np.asarray([descriptor.label]),
            "roi_index_bounds": np.asarray(descriptor.spatial_bounds, dtype=np.int32),
            "roi_physical_bounds": descriptor.physical_bounds(coords),
        }

    def _has_time_axis(self):
        core = self.__dict__.get("core")
        raw_data = getattr(core, "raw_data", None)
        return (
            bool(getattr(core, "has_time_axis", False))
            and raw_data is not None
            and int(raw_data.shape[3]) > 1
        )

    def _set_time_axis_ui_visible(self, visible, *, animate=True):
        """按数据与当前页能力控制时间组显隐。"""
        spec = self._control_state_owner(self.left_workspace.current_spec())
        timeline_bar = self.__dict__.get("timeline_bar")
        if timeline_bar is not None:
            timeline_bar.set_timeline_visible(
                bool(visible) and self._time_page_editable(spec), animate=animate
            )

    def _update_time_slider_state(self):
        bar = self.__dict__.get("timeline_bar")
        if bar is not None:
            spec = self._control_state_owner(self.left_workspace.current_spec())
            bar.slider_time.setEnabled(self._time_page_editable(spec))

    def _configure_time_controls(self):
        self._bind_time_interval(self.left_workspace.current_spec(), animate=True)

    def _can_export_curve_comparison(self, spec):
        return bool(
            spec is not None
            and spec.page_kind == self.COMPARISON_PAGE_KIND
            and spec.params.get("comparison_kind") == "edc_curve"
            and spec.params.get("x_match_policy") == "per_curve"
            and self._normalize_curve_snapshot(spec.params.get("base_curve")) is not None
        )

    def _can_export_edc_log(self, spec):
        """带真实曲线的对数页不需要活动数据源；空桩（无曲线）不算。"""
        return bool(
            spec is not None
            and spec.page_kind == self.LOG_1D_PAGE_KIND
            and self._normalize_curve_snapshot(spec.params.get("base_curve")) is not None
        )

    def _update_export_button_states(self):
        has_data = self.base_raw_data is not None
        active_spec = self.left_workspace.current_spec()
        can_capture = active_spec is not None
        snapshot_export = bool(
            active_spec is not None
            and (
                (active_spec.page_kind == "edc_curve" and active_spec.params.get("base_curve"))
                or self._can_export_curve_comparison(active_spec)
                or self._can_export_edc_log(active_spec)
            )
        )
        can_export = (
            (has_data or snapshot_export)
            and self._render_exact_ready
            and active_spec is not None
            and active_spec.page_kind != "control_panel"
            and (active_spec.page_kind != self.COMPARISON_PAGE_KIND
                 or self._can_export_curve_comparison(active_spec))
        )
        self.btn_tb_export.setEnabled(can_export)
        self.btn_tb_shot.setEnabled(can_capture)
        crop_button = getattr(self, "btn_tb_crop", None)
        if crop_button is not None:
            crop_button.setEnabled(has_data and active_spec is not None and active_spec.page_kind not in {"control_panel", self.PATH_SLICE_PAGE_KIND})
        # 裁空不再有独立按钮：裁剪 / 置空都在裁剪浮窗里执行。
        overlay = getattr(self, "canvas_tool_overlay", None)
        selection_button = getattr(overlay, "selection_button", None)
        if selection_button is not None:
            selection_button.setEnabled(
                has_data and active_spec is not None
                and active_spec.page_kind not in {"control_panel", self.PATH_SLICE_PAGE_KIND}
            )
        slice_dos_button = getattr(overlay, "slice_dos_button", None)
        if slice_dos_button is not None:
            slice_dos_button.setEnabled(
                bool(
                    has_data
                    and self._integration_action_available("builtin:slice_dos", active_spec)
                )
            )
        edc_button = getattr(overlay, "edc_button", None)
        if edc_button is not None:
            kind = getattr(active_spec, "page_kind", None)
            integral_axis = (
                self._integration_axis_index(active_spec)
                if kind in {"axis_integral", "axis_integral_crop"}
                else None
            )
            edc_button.setEnabled(
                bool(has_data and (kind == "home" or integral_axis in (0, 1, 2)))
            )

    @staticmethod
    def _format_filename_number(value):
        numeric_value = float(value)
        if abs(numeric_value) < 5e-7:
            numeric_value = 0.0
        text = f"{numeric_value:.2f}".rstrip("0").rstrip(".")
        return text or "0"

    @staticmethod
    def _sanitize_filename_component(text):
        cleaned = re.sub(r"\s+", "_", str(text).strip())
        cleaned = re.sub(r'[<>:"/\\|?*]+', "_", cleaned)
        cleaned = cleaned.strip("._")
        return cleaned or "data"

    def _get_loaded_npz_stem(self):
        return self._sanitize_filename_component(self.loaded_npz_stem)

    @staticmethod
    def _axis_plot_info(axis_index):
        axis_index = int(axis_index)
        if axis_index == 0:
            return {
                "x_key": "Y",
                "y_key": "E",
                "x_label": "ky",
                "y_label": "E",
                "integrated_axis_key": "X",
                "integrated_axis_label": "X",
            }
        if axis_index == 1:
            return {
                "x_key": "X",
                "y_key": "E",
                "x_label": "kx",
                "y_label": "E",
                "integrated_axis_key": "Y",
                "integrated_axis_label": "Y",
            }
        return {
            "x_key": "X",
            "y_key": "Y",
            "x_label": "kx",
            "y_label": "ky",
            "integrated_axis_key": "E",
            "integrated_axis_label": "E",
        }

    @staticmethod
    def _normalize_plot_rect(rect):
        if rect is None:
            return None
        x_low = int(min(rect["x_low"], rect["x_up"]))
        x_up = int(max(rect["x_low"], rect["x_up"]))
        y_low = int(min(rect["y_low"], rect["y_up"]))
        y_up = int(max(rect["y_low"], rect["y_up"]))
        return {
            "x_low": x_low,
            "x_up": x_up,
            "y_low": y_low,
            "y_up": y_up,
        }

    @staticmethod
    def _intersect_plot_rects(rect_a, rect_b):
        if rect_a is None:
            return None if rect_b is None else dict(rect_b)
        if rect_b is None:
            return dict(rect_a)
        x_low = max(int(rect_a["x_low"]), int(rect_b["x_low"]))
        x_up = min(int(rect_a["x_up"]), int(rect_b["x_up"]))
        y_low = max(int(rect_a["y_low"]), int(rect_b["y_low"]))
        y_up = min(int(rect_a["y_up"]), int(rect_b["y_up"]))
        if x_low > x_up or y_low > y_up:
            return None
        return {
            "x_low": x_low,
            "x_up": x_up,
            "y_low": y_low,
            "y_up": y_up,
        }

    def _axis_crop_rect_from_params(self, params):
        required = ("crop_k_low", "crop_k_up", "crop_e_low", "crop_e_up")
        if any(key not in params for key in required):
            return None
        return self._normalize_plot_rect(
            {
                "x_low": int(params["crop_k_low"]),
                "x_up": int(params["crop_k_up"]),
                "y_low": int(params["crop_e_low"]),
                "y_up": int(params["crop_e_up"]),
            }
        )

    @staticmethod
    def _crop_rect_export_array(crop_rect):
        return np.asarray(
            [
                int(crop_rect["x_low"]),
                int(crop_rect["x_up"]),
                int(crop_rect["y_low"]),
                int(crop_rect["y_up"]),
            ],
            dtype=np.int32,
        )

    def _resolved_axis_integral_params(self, spec):
        if spec is None:
            return None

        if self._is_current_page(spec) and spec.page_kind in {"axis_integral", "axis_integral_crop"}:
            self._persist_axis_integral_page_state(spec)

        params = spec.params
        axis_index = int(params.get("axis_index", 0))
        low = int(params.get("low", 0))
        up = int(params.get("up", low))
        if low > up:
            low, up = up, low
        mid_default = round((low + up) / 2)
        mid = int(np.clip(int(params.get("mid", mid_default)), low, up))
        resolved = {
            "axis_index": axis_index,
            "axis_name": params.get("axis_name"),
            "low": low,
            "up": up,
            "mid": mid,
        }
        if self._has_time_axis():
            resolved["time_interval"] = self._legacy_time_interval(
                spec, self._time_space_for_data()
            ).as_dict()
        t_low, t_up = self._time_indices_for_spec(spec)
        resolved.update(
            source_t_index=t_low,
            source_t_low=t_low,
            source_t_up=t_up,
            source_mode="time_integral" if t_up > t_low else "frame",
        )
        for key in ("source_3d", "axis_domain"):
            if params.get(key) is not None:
                resolved[key] = copy.deepcopy(params[key])
        return resolved

    def _build_axis_integral_base_context(self, spec, raw_data, coords):
        params = self._resolved_axis_integral_params(spec)
        if params is None:
            return None

        axis_index = int(params["axis_index"])
        data_2d = self._get_cached_axis_range_sum(spec, raw_data, params)
        if data_2d is None:
            return None
        axis_info = self._axis_plot_info(axis_index)
        plot_bounds = {
            "x_low": 0,
            "x_up": max(int(data_2d.shape[0]) - 1, 0),
            "y_low": 0,
            "y_up": max(int(data_2d.shape[1]) - 1, 0),
        }
        crop_rect = None
        if spec.page_kind == "axis_integral_crop":
            crop_rect = self._axis_crop_rect_from_params(spec.params)

        slice_info = {
            "axis": axis_index,
            "index": int(params["mid"]),
            "mode": "integral",
            "range": (int(params["low"]), int(params["up"])),
        }
        t_low, t_up = self._time_indices_for_spec(spec)
        if t_up > t_low:
            delay_axis = np.asarray(coords["delay"], dtype=np.float64)
            spatial_low = self.core.logical_to_physical(axis_info["integrated_axis_key"], int(params["low"]))
            spatial_up = self.core.logical_to_physical(axis_info["integrated_axis_key"], int(params["up"]))
            if int(params["low"]) == int(params["up"]):
                spatial_text = f"{axis_info['integrated_axis_label']}-Slice {spatial_low:.4g}"
            else:
                spatial_text = (
                    f"{axis_info['integrated_axis_label']}-Integral "
                    f"{spatial_low:.4g}~{spatial_up:.4g}"
                )
            assignment = getattr(self.__dict__.get("core"), "axis_assignment", None)
            if assignment is None or assignment.is_time:
                slice_info["title_override"] = (
                    f"Time-Integrated {spatial_text} "
                    f"(Delay {delay_axis[t_low]:.4g}~{delay_axis[t_up]:.4g})"
                )
            else:
                unit = resolve_axis_unit("scan", (self.core.coord_units or {}).get("delay"))
                unit_text = f" {unit}" if unit else ""
                slice_info["title_override"] = (
                    f"{assignment.display_scan_name}-Integrated {spatial_text} "
                    f"({delay_axis[t_low]:.4g}~{delay_axis[t_up]:.4g}{unit_text})"
                )

        context = {
            "view": "2d",
            "data": np.asarray(data_2d, dtype=np.float64),
            "slice_info": slice_info,
            "coords": coords,
            "plot_axes": {
                "x_key": axis_info["x_key"],
                "y_key": axis_info["y_key"],
                "x_label": axis_info["x_label"],
                "y_label": axis_info["y_label"],
            },
            "plot_logical_bounds": plot_bounds,
            "crop_rect": crop_rect,
            "integral_params": params,
            "rotation_angle": self._rotation_angle_for_spec(spec),
        }
        descriptor = raw_data.descriptor if isinstance(raw_data, ScopedDataVolume) else None
        if (
            descriptor is not None
            and not descriptor.is_full
            and abs(float(self.rotation_angle)) < 1e-6
        ):
            axis_by_key = {"X": 0, "Y": 1, "E": 2}
            x_axis = axis_by_key[axis_info["x_key"]]
            y_axis = axis_by_key[axis_info["y_key"]]
            compact_bounds = {
                "x_low": descriptor.axis_bounds(x_axis)[0],
                "x_up": descriptor.axis_bounds(x_axis)[1],
                "y_low": descriptor.axis_bounds(y_axis)[0],
                "y_up": descriptor.axis_bounds(y_axis)[1],
            }
            context["compact_data"] = np.asarray(
                data_2d[
                    descriptor.spatial_slices[x_axis],
                    descriptor.spatial_slices[y_axis],
                ],
                dtype=np.float64,
            )
            context["compact_plot_logical_bounds"] = compact_bounds
        return context

    def _apply_axis_crop_to_context(self, context, crop_rect):
        if context is None or crop_rect is None:
            return context

        plot_bounds = context.get("plot_logical_bounds")
        cropped_rect = self._intersect_plot_rects(self._normalize_plot_rect(crop_rect), plot_bounds)
        if cropped_rect is None:
            return context

        x_low = int(cropped_rect["x_low"])
        x_up = int(cropped_rect["x_up"])
        y_low = int(cropped_rect["y_low"])
        y_up = int(cropped_rect["y_up"])

        x_slice = slice(x_low, x_up + 1)
        y_slice = slice(y_low, y_up + 1)
        plot_axes = context["plot_axes"]
        coords = context["coords"]
        x_coords = np.asarray(coords[plot_axes["x_key"]], dtype=np.float64)[x_slice]
        y_coords = np.asarray(coords[plot_axes["y_key"]], dtype=np.float64)[y_slice]

        slice_info = dict(context["slice_info"])
        slice_info["extent_override"] = [
            float(x_coords[0]),
            float(x_coords[-1]),
            float(y_coords[0]),
            float(y_coords[-1]),
        ]

        updated = dict(context)
        updated["data"] = np.asarray(context["data"][x_slice, y_slice], dtype=np.float64)
        updated["slice_info"] = slice_info
        updated["plot_logical_bounds"] = cropped_rect
        updated["crop_rect"] = cropped_rect
        compact_bounds = context.get("compact_plot_logical_bounds")
        compact_data = context.get("compact_data")
        if compact_bounds is not None and compact_data is not None:
            compact_crop = self._intersect_plot_rects(compact_bounds, cropped_rect)
            if compact_crop is not None:
                compact_x_offset = int(compact_crop["x_low"]) - int(compact_bounds["x_low"])
                compact_y_offset = int(compact_crop["y_low"]) - int(compact_bounds["y_low"])
                updated["compact_data"] = np.asarray(
                    compact_data[
                        compact_x_offset : compact_x_offset
                        + int(compact_crop["x_up"] - compact_crop["x_low"])
                        + 1,
                        compact_y_offset : compact_y_offset
                        + int(compact_crop["y_up"] - compact_crop["y_low"])
                        + 1,
                    ],
                    dtype=np.float64,
                )
                updated["compact_plot_logical_bounds"] = compact_crop
        return updated

    def _get_axis_integral_export_context(self, spec, raw_data, coords):
        if raw_data is None:
            return None
        params = self._resolved_axis_integral_params(spec)
        context = self._build_axis_integral_base_context(spec, raw_data, coords)
        if params is None or context is None:
            return None

        axis_index = int(params["axis_index"])
        axis_max = raw_data.shape[axis_index] - 1
        low = int(np.clip(min(int(params["low"]), int(params["up"])), 0, axis_max))
        up = int(np.clip(max(int(params["low"]), int(params["up"])), 0, axis_max))
        mid = int(np.clip(int(params["mid"]), low, up))
        axis_key = {0: "X", 1: "Y", 2: "E"}.get(axis_index, "X")
        axis_tag = {0: "x", 1: "y", 2: "z"}.get(axis_index, "x")
        axis_info = self._axis_plot_info(axis_index)
        sample = np.asarray(context["data"], dtype=np.float32)
        descriptor = (
            raw_data.descriptor
            if isinstance(raw_data, ScopedDataVolume) and not spec.params.get("source_3d")
            else None
        )
        if descriptor is not None and not descriptor.is_full:
            remaining_axes = [axis for axis in range(3) if axis != axis_index]
            sample = sample[
                descriptor.spatial_slices[remaining_axes[0]],
                descriptor.spatial_slices[remaining_axes[1]],
            ]
        export_data = {
            "sample": sample,
            "integrated_axis": np.asarray([axis_info["integrated_axis_label"]]),
            "integrated_range": np.asarray(
                [
                    self.core.logical_to_physical(axis_key, low),
                    self.core.logical_to_physical(axis_key, up),
                ],
                dtype=np.float32,
            ),
            "integrated_center": np.asarray(
                [self.core.logical_to_physical(axis_key, mid)], dtype=np.float32
            ),
        }
        if axis_index == 0:
            y_slice = descriptor.spatial_slices[1] if descriptor is not None else slice(None)
            e_slice = descriptor.spatial_slices[2] if descriptor is not None else slice(None)
            export_data["ky"] = np.asarray(coords["Y"][y_slice], dtype=np.float32)
            export_data["E"] = np.asarray(coords["E"][e_slice], dtype=np.float32)
        elif axis_index == 1:
            x_slice = descriptor.spatial_slices[0] if descriptor is not None else slice(None)
            e_slice = descriptor.spatial_slices[2] if descriptor is not None else slice(None)
            export_data["kx"] = np.asarray(coords["X"][x_slice], dtype=np.float32)
            export_data["E"] = np.asarray(coords["E"][e_slice], dtype=np.float32)
        else:
            x_slice = descriptor.spatial_slices[0] if descriptor is not None else slice(None)
            y_slice = descriptor.spatial_slices[1] if descriptor is not None else slice(None)
            export_data["kx"] = np.asarray(coords["X"][x_slice], dtype=np.float32)
            export_data["ky"] = np.asarray(coords["Y"][y_slice], dtype=np.float32)
        export_data.update(self._time_interval_export_metadata(spec, coords))

        low_text = self._format_filename_number(self.core.logical_to_physical(axis_key, low))
        up_text = self._format_filename_number(self.core.logical_to_physical(axis_key, up))
        mid_text = self._format_filename_number(self.core.logical_to_physical(axis_key, mid))
        default_name = self._sanitize_filename_component(
            f"{low_text}_{up_text}_{mid_text}_{axis_tag}_{self._get_loaded_npz_stem()}"
        )
        return {"export_data": export_data, "default_name": default_name}

    def _time_interval_export_metadata(self, spec, coords):
        delay_values = coords.get("delay")
        delay_axis = np.asarray([] if delay_values is None else delay_values, dtype=np.float64)
        if delay_axis.size == 0:
            return {}
        t_low, t_up = self._time_indices_for_spec(spec)
        assignment = getattr(self.__dict__.get("core"), "axis_assignment", None)
        if assignment is not None and not assignment.has_scan:
            return {}
        if assignment is None or assignment.is_time:
            return {
                "source_t_indices": np.asarray([t_low, t_up], dtype=np.int32),
                "source_t_range": np.asarray([delay_axis[t_low], delay_axis[t_up]], dtype=np.float32),
            }
        interval = self._time_interval_for_spec(spec)
        scan_range = (
            (interval.low, interval.up)
            if interval is not None
            else tuple(sorted((delay_axis[t_low], delay_axis[t_up])))
        )
        return {
            "scan_coordinates": np.asarray(delay_axis, dtype=np.float64),
            "scan_type": np.asarray([str(assignment.scan_kind)]),
            "scan_name": np.asarray([str(assignment.display_scan_name)]),
            "scan_unit": np.asarray([str(self.core.coord_units.get("delay") or "")]),
            "scan_range": np.asarray(scan_range, dtype=np.float64),
            "scan_indices": np.asarray([t_low, t_up], dtype=np.int32),
        }

    def _get_axis_integral_crop_export_context(self, spec, raw_data, coords):
        context = self._get_axis_integral_crop_context(spec, raw_data, coords)
        if context is None:
            return None

        plot_axes = context["plot_axes"]
        plot_bounds = dict(context["plot_logical_bounds"])
        descriptor = raw_data.descriptor if isinstance(raw_data, ScopedDataVolume) else None
        sample = np.asarray(context["data"], dtype=np.float32)
        if descriptor is not None and not descriptor.is_full:
            axis_by_key = {"X": 0, "Y": 1, "E": 2}
            scope_rect = {
                "x_low": descriptor.axis_bounds(axis_by_key[plot_axes["x_key"]])[0],
                "x_up": descriptor.axis_bounds(axis_by_key[plot_axes["x_key"]])[1],
                "y_low": descriptor.axis_bounds(axis_by_key[plot_axes["y_key"]])[0],
                "y_up": descriptor.axis_bounds(axis_by_key[plot_axes["y_key"]])[1],
            }
            compact_bounds = self._intersect_plot_rects(plot_bounds, scope_rect)
            if compact_bounds is not None:
                x_offset = int(compact_bounds["x_low"]) - int(plot_bounds["x_low"])
                y_offset = int(compact_bounds["y_low"]) - int(plot_bounds["y_low"])
                sample = sample[
                    x_offset : x_offset + int(compact_bounds["x_up"] - compact_bounds["x_low"]) + 1,
                    y_offset : y_offset + int(compact_bounds["y_up"] - compact_bounds["y_low"]) + 1,
                ]
                plot_bounds = compact_bounds
        x_low = int(plot_bounds["x_low"])
        x_up = int(plot_bounds["x_up"])
        y_low = int(plot_bounds["y_low"])
        y_up = int(plot_bounds["y_up"])
        params = self._resolved_axis_integral_params(spec)
        axis_info = self._axis_plot_info(params["axis_index"])
        x_values = np.asarray(coords[plot_axes["x_key"]][x_low:x_up + 1], dtype=np.float32)
        y_values = np.asarray(coords[plot_axes["y_key"]][y_low:y_up + 1], dtype=np.float32)

        export_data = {
            "sample": sample,
            "integrated_axis": np.asarray([axis_info["integrated_axis_label"]]),
            "integrated_range": np.asarray(
                [
                    self.core.logical_to_physical(axis_info["integrated_axis_key"], int(params["low"])),
                    self.core.logical_to_physical(axis_info["integrated_axis_key"], int(params["up"])),
                ],
                dtype=np.float32,
            ),
            "integrated_center": np.asarray(
                [
                    self.core.logical_to_physical(
                        axis_info["integrated_axis_key"],
                        int(params["mid"]),
                    )
                ],
                dtype=np.float32,
            ),
            "crop_range": np.asarray(
                [
                    self.core.logical_to_physical(plot_axes["x_key"], x_low),
                    self.core.logical_to_physical(plot_axes["x_key"], x_up),
                    self.core.logical_to_physical(plot_axes["y_key"], y_low),
                    self.core.logical_to_physical(plot_axes["y_key"], y_up),
                ],
                dtype=np.float32,
            ),
        }
        export_data.update(self._time_interval_export_metadata(spec, coords))
        if plot_axes["y_key"] == "E":
            export_data["k"] = x_values
            export_data["E"] = y_values
        else:
            export_data[plot_axes["x_label"]] = x_values
            export_data[plot_axes["y_label"]] = y_values
        default_name = self._sanitize_filename_component(
            f"{axis_info['integrated_axis_label']}_integral_crop_{plot_axes['x_label']}_{x_low}_{x_up}_{plot_axes['y_label']}_{y_low}_{y_up}_{self._get_loaded_npz_stem()}"
        )
        return {"export_data": export_data, "default_name": default_name}

    @staticmethod
    def _integral_momentum_axis_info(axis_index):
        """X/Y 积分页的动量轴与被积轴：``0`` 是 X 积分（ky 轴），``1`` 是 Y 积分。"""
        axis_index = int(axis_index)
        if axis_index == 0:
            return {
                "k_axis_key": "Y",
                "k_axis_label": "ky",
                "integrated_axis_label": "X",
            }
        if axis_index == 1:
            return {
                "k_axis_key": "X",
                "k_axis_label": "kx",
                "integrated_axis_label": "Y",
            }
        return None

    def _extract_slice_data(self, data_3d, axis_idx, index):
        descriptor = scoped_descriptor_from_array(data_3d)
        if descriptor is not None and not descriptor.is_full:
            axis_idx = int(axis_idx)
            remaining_axes = [axis for axis in range(3) if axis != axis_idx]
            output = np.zeros(
                tuple(descriptor.full_shape[axis] for axis in remaining_axes),
                dtype=np.float32,
            )
            local_index = descriptor.local_index(axis_idx, int(index))
            if local_index is None:
                return output
            compact = np.take(np.asarray(data_3d), local_index, axis=axis_idx)
            output_slices = tuple(descriptor.spatial_slices[axis] for axis in remaining_axes)
            output[output_slices] = compact
            return output

        safe_index = int(np.clip(index, 0, data_3d.shape[axis_idx] - 1))
        if axis_idx == 0:
            return data_3d[safe_index, :, :]
        if axis_idx == 1:
            return data_3d[:, safe_index, :]
        return data_3d[:, :, safe_index]

    @staticmethod
    def _source_domain_metadata(raw_data, data_3d):
        source_descriptor = (
            raw_data.descriptor if isinstance(raw_data, ScopedDataVolume)
            else scoped_descriptor_from_array(data_3d)
        )
        metadata = {}
        if source_descriptor is not None and not source_descriptor.is_full:
            metadata.update(
                source_data_bounds=source_descriptor.spatial_bounds,
                full_shape=source_descriptor.full_shape[:3],
            )
        current_descriptor = scoped_descriptor_from_array(data_3d)
        if current_descriptor is not None and not current_descriptor.is_full:
            metadata.update(
                data_bounds=current_descriptor.spatial_bounds,
                full_shape=current_descriptor.full_shape[:3],
            )
        return metadata

    def _get_home_render_context(self, spec, raw_data, coords):
        if raw_data is None:
            return None

        params = spec.params or {}
        data_3d = self._get_rotated_time_range_for_spec(raw_data, spec)

        rotation_angle = self._rotation_angle_for_spec(spec)
        slice_info = params.get("home_slice_info", self.home_slice_info)
        if slice_info is not None:
            axis_index = int(slice_info["axis"])
            if slice_info.get("mode") == "integral" or "range" in slice_info:
                low, up = slice_info.get("range", (slice_info["index"], slice_info["index"]))
                data_2d = self._get_axis_integrated_data_from_raw(data_3d, axis_index, low, up)
            else:
                data_2d = self._extract_slice_data(data_3d, axis_index, slice_info["index"])
            return {
                "view": "2d", "data": data_2d, "slice_info": slice_info,
                "coords": coords, "rotation_angle": rotation_angle,
                **self._source_domain_metadata(raw_data, data_3d),
            }

        descriptor = scoped_descriptor_from_array(data_3d)
        context = {
            "view": "3d",
            "data": data_3d,
            "clip_ranges": params.get("clip_ranges", self.clip_ranges),
            "coords": coords,
            "rotation_angle": rotation_angle,
            **self._source_domain_metadata(raw_data, data_3d),
        }
        if descriptor is not None and not descriptor.is_full:
            context.update(
                {
                    "data_bounds": descriptor.spatial_bounds,
                    "full_shape": descriptor.full_shape[:3],
                    "include_zero": True,
                }
            )
            # The compact grid already occupies exactly the committed ROI.
            # Reapplying the same clipping planes is redundant and can expose
            # mapper-dependent boundary/resampling artefacts.
            context["clip_ranges"] = None
        return context

    def _is_current_page(self, spec):
        current_spec = self.left_workspace.current_spec()
        current_page_id = getattr(current_spec, "page_id", None)
        return current_page_id is not None and current_page_id == getattr(spec, "page_id", None)

    def _build_axis_request_params(self, axis_index=None):
        current = self.left_workspace.current_spec()
        if axis_index is None:
            axis_index = self._axis_index_for_interval(current) if current is not None else 0
        axis_index = int(axis_index)
        axis_name = ["X轴", "Y轴", "Z轴"][axis_index]
        low, up, mid = self._axis_input_logical_values()

        params = {
            "axis_index": axis_index,
            "axis_name": axis_name,
            "low": int(low),
            "up": int(up),
            "mid": int(mid),
            "source_page_kind": "home",
        }
        time_interval = self.__dict__.get("time_interval")
        if time_interval is not None:
            params["time_interval"] = time_interval.as_dict()
        # 区间可能停在采样点之间：整数下标表达不了，把物理区间原样带给新页面。
        # 锁定是编辑方式而不是数据属性，新页面和「新数据默认未锁定」保持一致。
        interval = self.__dict__.get("axis_interval")
        space = self._axis_space_for_index(axis_index)
        if interval is not None and interval.axis_key == space.key:
            state = interval.as_dict()
            state["locked"] = False
            params["axis_interval"] = state
        return params

    def _compute_frozen_axis_source(self, snapshot, *, time_interval=None, rotation_angle=None):
        if not isinstance(snapshot, dict):
            return None
        kind = str(snapshot.get("page_kind") or "")
        if kind not in {"home", "second_derivative"}:
            return None
        params = copy.deepcopy(snapshot.get("params") or {})
        if isinstance(time_interval, dict):
            params["time_interval"] = copy.deepcopy(time_interval)
        source_spec = AnalysisPageSpec(
            page_id="__axis_slice_source__",
            title="切片来源",
            page_kind=kind,
            source_module="axis_slice",
            params=params,
            data_scope_id=str(snapshot.get("data_scope_id", "full")),
        )
        source_spec._local_crop_cache_owner = str(
            snapshot.get("cache_page_id", source_spec.page_id)
        )
        previous_rotation = self.rotation_angle
        source_rotation = (
            snapshot.get("rotation_angle", previous_rotation)
            if rotation_angle is None else rotation_angle
        )
        try:
            self.rotation_angle = float(source_rotation)
            context = self._compute_render_context(source_spec)
        finally:
            self.rotation_angle = previous_rotation
        if context is None or context.get("crop_empty") or context.get("view") != "3d":
            return None
        if context.get("data_bounds") is not None and scoped_descriptor_from_array(context["data"]) is None:
            full_shape = tuple(context.get("full_shape", self.core.raw_data.shape[:3]))
            descriptor = DataScopeDescriptor(
                "axis_slice_source", full_shape + (int(self.core.raw_data.shape[3]),),
                tuple(int(value) for value in context["data_bounds"]),
            )
            context = dict(context, data=ScopedSpatialArray(context["data"], descriptor))
        return context

    def _derived_source_spec(self, snapshot, *, time_interval=None):
        if not isinstance(snapshot, dict):
            return None
        kind = str(snapshot.get("page_kind") or "")
        if kind not in {"home", "axis_integral", "axis_integral_crop", "second_derivative"}:
            return None
        params = copy.deepcopy(snapshot.get("params") or {})
        if isinstance(time_interval, dict):
            params["time_interval"] = copy.deepcopy(time_interval)
        source_spec = AnalysisPageSpec(
            page_id="__derived_spatial_source__",
            title="派生页来源",
            page_kind=kind,
            source_module="derived_source",
            params=params,
            data_scope_id=str(snapshot.get("data_scope_id", "full")),
        )
        source_spec._local_crop_cache_owner = str(
            snapshot.get("cache_page_id", source_spec.page_id)
        )
        return source_spec

    def _compute_derived_source_context(self, snapshot, *, time_interval=None):
        source_spec = self._derived_source_spec(snapshot, time_interval=time_interval)
        if source_spec is None:
            return None, None, None
        previous_rotation = self.rotation_angle
        try:
            self.rotation_angle = float(snapshot.get("rotation_angle", previous_rotation))
            raw_data, coords = self._get_display_state_for_spec(source_spec)
            if raw_data is None or coords is None:
                return None, None, None
            context = self._compute_render_context(source_spec)
        finally:
            self.rotation_angle = previous_rotation
        return raw_data, coords, context

    def _get_3d_source_context_for_axis(self, spec, raw_data):
        if spec.params.get("source_3d"):
            return self._compute_frozen_axis_source(
                spec.params["source_3d"],
                time_interval=spec.params.get("time_interval"),
                rotation_angle=self._rotation_angle_for_spec(spec),
            )
        data_3d = self._get_rotated_time_range_for_spec(raw_data, spec)
        context = {
            "view": "3d",
            "data": data_3d,
            "rotation_angle": self._rotation_angle_for_spec(spec),
            "clip_ranges": copy.deepcopy(spec.params.get("clip_ranges")),
            **self._source_domain_metadata(raw_data, data_3d),
        }
        descriptor = scoped_descriptor_from_array(context["data"])
        if descriptor is not None:
            context["data_scope"] = descriptor
        return context

    def _compute_slice_dos(self, raw_data, logical_bounds, *, angle=None):
        clip_info = self._get_clip_slices(logical_bounds)
        if clip_info is None:
            return None

        slices, index_bounds = clip_info
        angle = float(self.rotation_angle if angle is None else angle)
        if abs(angle) >= 1e-6:
            intensities = []
            for t_index in range(raw_data.shape[3]):
                frame = self._get_rotated_time_range(
                    raw_data, t_index, t_index, angle=angle
                )
                intensities.append(np.sum(
                    frame[slices[0], slices[1], slices[2]], dtype=np.float64
                ))
            return np.asarray(intensities)
        if isinstance(raw_data, ScopedDataVolume):
            compact, _intersection = raw_data.extract_bounds(tuple(index_bounds))
            if compact.size == 0:
                return np.zeros(raw_data.shape[3], dtype=np.float32)
            return np.sum(compact, axis=(0, 1, 2), dtype=np.float32)
        return np.sum(raw_data[slices[0], slices[1], slices[2], :], axis=(0, 1, 2))

    def _get_slice_dos_context(self, spec, raw_data, coords):
        frozen = spec.params.get("measured_scan")
        assignment = getattr(self.__dict__.get("core"), "axis_assignment", None)
        is_time = assignment is None or assignment.is_time
        scan_name = "Time" if is_time else assignment.display_scan_name
        return {
            "view": "1d",
            "x_data": frozen["x"] if frozen is not None else coords["delay"],
            "y_data": self._compute_slice_dos_for_spec(spec, raw_data, coords),
            "title": f"Slice Integrated Intensity vs {scan_name}",
            "xlabel": self._axis_label_text("delay"),
            "x_axis_key": "delay",
        }

    def _compute_slice_dos_for_spec(self, spec, raw_data, coords):
        if "measured_scan" in spec.params:
            return spec.params["measured_scan"]["y"]
        source = spec.params.get("slice_source")
        if source is None:
            return self._compute_slice_dos(
                raw_data,
                spec.params["clip_ranges"],
                angle=spec.params.get("source_rotation_angle"),
            )

        source_page = source.get("source_page")
        boxes = source.get("selection_regions") or ()
        if isinstance(source_page, dict):
            regions = source_page.get("params", {}).get("crop_regions") or ()
            has_erasure = any(region.get("operation") == "erase" for region in regions)
            intensities = []
            for t_index in range(raw_data.shape[3]):
                interval = AxisInterval.from_indices(
                    coords["delay"], t_index, t_index, locked=True, axis_key="delay"
                )
                _source_raw, _source_coords, context = self._compute_derived_source_context(
                    source_page,
                    time_interval=interval.as_dict(),
                )
                if context is None or context.get("crop_empty"):
                    intensities.append(np.nan)
                else:
                    intensities.append(
                        self._slice_dos_frame_sum(context, boxes, has_erasure=has_erasure)
                    )
            return np.asarray(intensities)

        # Rebuild the frozen spatial source for each delay, then replay the
        # same crop chain as the 2D view. Never read the live source page here.
        template = source["context"]
        regions = source["crop_regions"]
        has_erasure = any(region.get("operation") == "erase" for region in regions)
        intensities = []
        for t_index in range(raw_data.shape[3]):
            frame = self._get_rotated_time_range(raw_data, t_index, t_index)
            context = dict(template, coords=coords)
            if template["view"] == "3d":
                context["data"] = frame
            else:
                info = template["slice_info"]
                axis = int(info["axis"])
                if info.get("mode") == "integral":
                    low, up = info["range"]
                    data = self._get_axis_integrated_data_from_raw(frame, axis, low, up)
                else:
                    data = self._extract_slice_data(frame, axis, info["index"])
                rect = template["plot_logical_bounds"]
                context["data"] = data[
                    int(rect["x_low"]):int(rect["x_up"]) + 1,
                    int(rect["y_low"]):int(rect["y_up"]) + 1,
                ]
            context = apply_crop_regions(context, regions)
            if context.get("crop_empty"):
                intensities.append(np.nan)
            else:
                # Erased samples are NaNs and contribute no intensity.
                intensities.append(
                    self._slice_dos_frame_sum(context, boxes, has_erasure=has_erasure)
                )
        return np.asarray(intensities)

    @staticmethod
    def _slice_dos_frame_sum(context, boxes, *, has_erasure=False):
        """一帧的积分强度；有盒框时只累加各盒框的并集，重叠处只算一次。"""
        if boxes:
            mask = selections_union_mask(context, boxes)
            if mask is None or not np.any(mask):
                return np.nan
            data = np.asarray(context["data"])[mask]
        else:
            data = context["data"]
        return np.nansum(data, dtype=np.float64) if has_erasure else np.sum(data, dtype=np.float64)

    def _build_axis_source_spec_from_params(self, params, *, page_id="axis_source", title="axis_source"):
        axis_index = int(params.get("axis_index", -1))
        if axis_index not in (0, 1, 2):
            return None

        low = int(params.get("integral_low", params.get("low", 0)))
        up = int(params.get("integral_up", params.get("up", low)))
        if low > up:
            low, up = up, low
        mid_default = round((low + up) / 2)
        spec_params = {
            "axis_index": axis_index,
            "low": int(low),
            "up": int(up),
            "mid": int(params.get("integral_mid", params.get("mid", mid_default))),
        }
        for key in (
            "time_interval", "source_mode", "source_page_kind", "source_t_index",
            "source_t_low", "source_t_up", "t_low", "t_up", "source_rotation_angle",
        ):
            if key in params:
                spec_params[key] = copy.deepcopy(params[key])

        for key in ("source_3d", "axis_domain"):
            if params.get(key) is not None:
                spec_params[key] = copy.deepcopy(params[key])
        crop_rect = self._axis_crop_rect_from_params(params)
        page_kind = "axis_integral_crop" if crop_rect is not None else "axis_integral"
        if crop_rect is not None:
            spec_params.update(
                {
                    "crop_k_low": int(crop_rect["x_low"]),
                    "crop_k_up": int(crop_rect["x_up"]),
                    "crop_e_low": int(crop_rect["y_low"]),
                    "crop_e_up": int(crop_rect["y_up"]),
                }
            )

        source_spec = AnalysisPageSpec(
            page_id=page_id,
            title=title,
            page_kind=page_kind,
            source_module="data_process",
            params=spec_params,
        )
        if self._has_time_axis():
            source_spec.params["time_interval"] = self._legacy_time_interval(
                source_spec, self._time_space_for_data()
            ).as_dict()
        return source_spec

    def _build_axis_like_context_from_params(self, raw_data, coords, params):
        source_spec = self._build_axis_source_spec_from_params(params)
        if source_spec is None:
            return None
        if source_spec.page_kind == "axis_integral_crop":
            return self._get_axis_integral_crop_context(source_spec, raw_data, coords)
        return self._get_axis_integral_context(source_spec, raw_data, coords)

    def _get_frozen_energy_dos_context(self, spec, coords):
        snapshot = spec.params.get("energy_source")
        if not isinstance(snapshot, dict):
            return None
        _source_raw, source_coords, context = self._compute_derived_source_context(
            snapshot, time_interval=spec.params.get("time_interval")
        )
        if context is None or context.get("crop_empty"):
            return None
        source_coords = source_coords or coords
        t_low, t_up = self._time_indices_for_spec(spec)
        delay_text = self._current_delay_text(t_low)
        if t_up != t_low:
            delay_text = f"{delay_text}~{self._current_delay_text(t_up)}"

        if context.get("view") == "2d":
            plot_axes = context["plot_axes"]
            if plot_axes.get("y_key") != "E":
                return None
            plot_bounds = context["plot_logical_bounds"]
            y_low = int(plot_bounds["y_low"])
            y_up = int(plot_bounds["y_up"])
            energy_axis = np.asarray(source_coords["E"], dtype=np.float64)[y_low:y_up + 1]
            axis_label = {
                0: "X-integral", 1: "Y-integral"
            }.get(int(spec.params.get("axis_index", -1)), "Axis-integral")
            crop_suffix = self._crop_rect_title_suffix(spec.params)
            return {
                "view": "1d",
                "x_data": energy_axis,
                "y_data": np.nansum(context["data"], axis=0, dtype=np.float64),
                "title": f"Energy DOS ({axis_label}{crop_suffix})",
                "xlabel": "Energy (eV)",
                "x_axis_key": "E",
                "plot_axes": plot_axes,
                "plot_logical_bounds": plot_bounds,
            }
        if context.get("view") != "3d":
            return None

        data_3d = context["data"]
        descriptor = scoped_descriptor_from_array(data_3d)
        data_bounds = context.get("data_bounds")
        energy_axis = np.asarray(source_coords["E"], dtype=np.float64)
        clipped = False
        clip_ranges = spec.params.get("clip_ranges")
        if clip_ranges is not None and descriptor is None and data_bounds is None:
            clip_info = self._get_clip_slices(clip_ranges)
            if clip_info is not None:
                slices, _ = clip_info
                data_3d = data_3d[slices[0], slices[1], slices[2]]
                energy_axis = energy_axis[slices[2]]
                clipped = True
        if descriptor is not None and not descriptor.is_full:
            # ROI 作用域：只给作用域内的能量坐标与强度，不在 ROI 外捏造零值平台。
            compact_intensity = np.nansum(
                np.asarray(data_3d), axis=(0, 1), dtype=np.float64
            )
            energy_axis = energy_axis[descriptor.spatial_slices[2]]
            intensity = compact_intensity
        elif data_bounds is not None:
            e_low, e_up = (int(value) for value in data_bounds[4:6])
            energy_axis = energy_axis[e_low:e_up + 1]
            intensity = np.nansum(data_3d, axis=(0, 1), dtype=np.float64)
        else:
            intensity = np.nansum(data_3d, axis=(0, 1), dtype=np.float64)
        return {
            "view": "1d",
            "x_data": energy_axis,
            "y_data": intensity,
            "title": f"Energy DOS ({'Clipped, ' if clipped else ''}T={delay_text})",
            "xlabel": "Energy (eV)",
            "x_axis_key": "E",
        }

    def _get_energy_dos_context(self, spec, raw_data, coords):
        if spec.params.get("energy_source") is not None:
            return self._get_frozen_energy_dos_context(spec, coords)
        source_kind = spec.params.get("source_page_kind", "home")
        if source_kind == "axis_integral":
            source_context = self._build_axis_like_context_from_params(raw_data, coords, spec.params)
            if source_context is None:
                return None

            plot_axes = source_context["plot_axes"]
            plot_bounds = source_context["plot_logical_bounds"]
            y_low = int(plot_bounds["y_low"])
            y_up = int(plot_bounds["y_up"])
            energy_axis = np.asarray(coords[plot_axes["y_key"]], dtype=np.float64)[y_low:y_up + 1]
            axis_label = {0: "X-integral", 1: "Y-integral"}.get(int(spec.params.get("axis_index", -1)), "Axis-integral")
            crop_suffix = self._crop_rect_title_suffix(spec.params)
            return {
                "view": "1d",
                "x_data": energy_axis,
                "y_data": np.sum(source_context["data"], axis=0),
                "title": f"Energy DOS ({axis_label}{crop_suffix})",
                "xlabel": "Energy (eV)",
                "x_axis_key": "E",
                "plot_axes": plot_axes,
                "plot_logical_bounds": plot_bounds,
            }

        data_3d = self._get_rotated_time_range_for_spec(raw_data, spec)
        t_low, t_up = self._time_indices_for_spec(spec)
        energy_axis = np.asarray(coords["E"], dtype=np.float64)
        descriptor = scoped_descriptor_from_array(data_3d)
        clipped = False
        clip_ranges = spec.params.get("clip_ranges")
        if clip_ranges is not None and descriptor is None:
            clip_info = self._get_clip_slices(clip_ranges)
            if clip_info is not None:
                slices, _ = clip_info
                data_3d = data_3d[slices[0], slices[1], slices[2]]
                energy_axis = energy_axis[slices[2]]
                clipped = True
        if descriptor is not None and not descriptor.is_full:
            # ROI 作用域：只给作用域内的能量坐标与强度，画面、出版图与数据文件同域同点数。
            compact_intensity = np.sum(
                np.asarray(data_3d),
                axis=(0, 1),
                dtype=np.float32,
            )
            energy_axis = energy_axis[descriptor.spatial_slices[2]]
            intensity = compact_intensity
        else:
            intensity = np.sum(data_3d, axis=(0, 1))
        delay_text = self._current_delay_text(t_low)
        if t_up != t_low:
            delay_text = f"{delay_text}~{self._current_delay_text(t_up)}"
        return {
            "view": "1d",
            "x_data": energy_axis,
            "y_data": intensity,
            "title": f"Energy DOS ({'Clipped, ' if clipped else ''}T={delay_text})",
            "xlabel": "Energy (eV)",
            "x_axis_key": "E",
        }

    def _edc_curve_title(self, params):
        crop_rect = self._axis_crop_rect_from_params(params)
        if crop_rect is None:
            return "EDC Curve"

        kx_low = self._format_filename_number(self.core.logical_to_physical("X", int(crop_rect["x_low"])))
        kx_up = self._format_filename_number(self.core.logical_to_physical("X", int(crop_rect["x_up"])))
        ky_low = self._format_filename_number(self.core.logical_to_physical("Y", int(crop_rect["y_low"])))
        ky_up = self._format_filename_number(self.core.logical_to_physical("Y", int(crop_rect["y_up"])))
        return f"EDC Curve [kx {kx_low}~{kx_up}, ky {ky_low}~{ky_up}]"

    def _build_edc_curve_context_from_params(self, raw_data, coords, params):
        if raw_data is None or coords is None:
            return None
        if int(params.get("axis_index", -1)) != 2:
            return None

        crop_rect = self._axis_crop_rect_from_params(params)
        if crop_rect is None:
            return None

        source_spec = self._build_axis_source_spec_from_params(params)
        if source_spec is None:
            return None
        source_context = self._get_3d_source_context_for_axis(source_spec, raw_data)
        source_volume = source_context["data"]
        source_data = np.asarray(source_volume, dtype=np.float64)
        descriptor = scoped_descriptor_from_array(source_volume)

        full_x_size = raw_data.shape[0]
        full_y_size = raw_data.shape[1]
        x_low = int(np.clip(crop_rect["x_low"], 0, full_x_size - 1))
        x_up = int(np.clip(crop_rect["x_up"], 0, full_x_size - 1))
        y_low = int(np.clip(crop_rect["y_low"], 0, full_y_size - 1))
        y_up = int(np.clip(crop_rect["y_up"], 0, full_y_size - 1))
        if x_low > x_up:
            x_low, x_up = x_up, x_low
        if y_low > y_up:
            y_low, y_up = y_up, y_low

        e_slice = slice(None)
        if descriptor is not None and not descriptor.is_full:
            # ROI 作用域：只给作用域内的能量坐标与强度，不在 ROI 外捏造零值平台。
            local_x = descriptor.local_range(0, x_low, x_up)
            local_y = descriptor.local_range(1, y_low, y_up)
            e_slice = descriptor.spatial_slices[2]
            if local_x is not None and local_y is not None:
                selected_cube = source_data[
                    local_x[0] : local_x[1] + 1,
                    local_y[0] : local_y[1] + 1,
                    :,
                ]
                intensity = np.sum(selected_cube, axis=(0, 1))
            else:
                intensity = np.zeros(
                    len(range(*e_slice.indices(descriptor.full_shape[2]))),
                    dtype=np.float64,
                )
        else:
            selected_cube = source_data[x_low:x_up + 1, y_low:y_up + 1, :]
            intensity = np.sum(selected_cube, axis=(0, 1))
        energy_axis = np.asarray(coords["E"], dtype=np.float64)[e_slice]

        t_low, t_up = self._time_indices_for_spec(source_spec)
        return {
            "view": "1d",
            "x_data": energy_axis,
            "y_data": intensity,
            "title": self._edc_curve_title(params),
            "xlabel": "Energy (eV)",
            "x_axis_key": "E",
            "crop_rect": {
                "x_low": x_low,
                "x_up": x_up,
                "y_low": y_low,
                "y_up": y_up,
            },
            "kx_range": (
                float(self.core.logical_to_physical("X", x_low)),
                float(self.core.logical_to_physical("X", x_up)),
            ),
            "ky_range": (
                float(self.core.logical_to_physical("Y", y_low)),
                float(self.core.logical_to_physical("Y", y_up)),
            ),
            "source_t_index": t_low,
            "source_t_value": float(coords["delay"][t_low]),
            "source_t_indices": (t_low, t_up),
            "source_t_range": (
                float(coords["delay"][t_low]),
                float(coords["delay"][t_up]),
            ),
        }

    def _get_edc_curve_context(self, spec, raw_data, coords):
        dynamic = self._recompute_edc_time_curves(spec)
        metadata_items = (
            dynamic["curve_metadata"]
            if dynamic is not None
            else spec.params.get("curve_metadata", ())
        )
        saved_curve = dynamic["curves"][0] if dynamic is not None else spec.params.get("base_curve")
        snapshot = self._normalize_curve_snapshot(saved_curve)
        if snapshot is None:
            return self._build_edc_curve_context_from_params(raw_data, coords, spec.params)
        context = {
            "view": "1d",
            "x_data": snapshot["x_data"],
            "y_data": snapshot["y_data"],
            "title": spec.title or snapshot["title"],
            "xlabel": snapshot.get("xlabel") or "Energy (eV)",
            "x_axis_key": snapshot.get("x_axis_key") or "E",
            "ylabel": "Intensity (a.u.)",
        }
        metadata = next(
            (
                item for item in metadata_items
                if item.get("curve_id") == snapshot.get("curve_id")
            ),
            None,
        )
        if metadata is None and metadata_items:
            metadata = metadata_items[0]
        if metadata:
            context.update(copy.deepcopy(metadata))
        if dynamic is not None:
            context["curve_metadata"] = copy.deepcopy(metadata_items)
        return self._freeze_coord_metadata(spec, context)

    def _get_curve_comparison_context(self, spec):
        comparison_kind = self._curve_kind_for_spec(spec)
        if comparison_kind not in self.COMPARABLE_1D_PAGE_KINDS:
            return None

        dynamic = self._recompute_edc_time_curves(spec)
        saved_curves = (
            dynamic["curves"]
            if dynamic is not None
            else [spec.params.get("base_curve"), *(spec.params.get("overlay_curves") or ())]
        )
        base_curve = self._normalize_curve_snapshot(saved_curves[0])
        if base_curve is None:
            return None
        base_curve["curve_kind"] = comparison_kind
        base_curve.update(curve_id=base_curve.get("curve_id") or "legacy:base", is_base=True,
                          palette_slot=base_curve.get("palette_slot", 0))

        curves = [base_curve]
        for index, curve in enumerate(saved_curves[1:]):
            normalized = self._normalize_curve_snapshot(curve)
            if normalized is None:
                continue
            if normalized.get("curve_kind") not in (None, comparison_kind):
                continue
            if (spec.params.get("x_match_policy") != "per_curve"
                    and not self._curve_x_data_matches(base_curve, normalized)):
                continue
            normalized["curve_kind"] = comparison_kind
            normalized.update(curve_id=normalized.get("curve_id") or f"legacy:overlay:{index}",
                              is_base=False, palette_slot=normalized.get("palette_slot", index + 1))
            curves.append(normalized)

        context = {
            "view": "1d_comparison",
            "title": spec.title,
            "xlabel": base_curve.get("xlabel") or "",
            "ylabel": "Intensity (a.u.)",
            "comparison_kind": comparison_kind,
            "x_match_policy": spec.params.get("x_match_policy", "shared"),
            "curves": curves,
        }
        if base_curve.get("x_axis_key"):
            context["x_axis_key"] = str(base_curve["x_axis_key"])
        if dynamic is not None:
            context["curve_metadata"] = copy.deepcopy(dynamic["curve_metadata"])
        return self._freeze_coord_metadata(spec, context)

    def _get_log_curve_context(self, spec):
        dynamic = self._recompute_edc_time_curves(spec)
        if dynamic is not None:
            saved_curves = []
            for curve in dynamic["curves"]:
                logged = copy.deepcopy(curve)
                logged["y_data"] = self._log10_curve_y(curve["y_data"]).astype(float).tolist()
                saved_curves.append(logged)
        else:
            saved_curves = [
                spec.params.get("base_curve"),
                *(spec.params.get("overlay_curves") or ()),
            ]
        base_curve = self._normalize_curve_snapshot(saved_curves[0])
        if base_curve is None:
            return None
        base_curve["curve_kind"] = self.LOG_1D_PAGE_KIND
        base_curve.update(curve_id=base_curve.get("curve_id") or "legacy:base", is_base=True,
                          palette_slot=base_curve.get("palette_slot", 0))

        curves = [base_curve]
        for index, curve in enumerate(saved_curves[1:]):
            normalized = self._normalize_curve_snapshot(curve)
            if normalized is None:
                continue
            if (spec.params.get("x_match_policy") != "per_curve"
                    and not self._curve_x_data_matches(base_curve, normalized)):
                continue
            normalized["curve_kind"] = self.LOG_1D_PAGE_KIND
            normalized.update(curve_id=normalized.get("curve_id") or f"legacy:overlay:{index}",
                              is_base=False, palette_slot=normalized.get("palette_slot", index + 1))
            curves.append(normalized)

        if len(curves) == 1:
            curve = curves[0]
            context = {
                "view": "1d",
                "x_data": curve["x_data"],
                "y_data": curve["y_data"],
                "title": spec.title,
                "xlabel": curve.get("xlabel") or "",
                # 保留曲线身份：冻结元数据（index_bounds 等）按 curve_id 找回。
                "curve_id": curve.get("curve_id"),
                "ylabel": "log10(Intensity) (a.u.)",
                "x_match_policy": spec.params.get("x_match_policy", "shared"),
            }
        else:
            context = {
                "view": "1d_comparison",
                "title": spec.title,
                "xlabel": base_curve.get("xlabel") or "",
                "ylabel": "log10(Intensity) (a.u.)",
                "comparison_kind": self.LOG_1D_PAGE_KIND,
                "x_match_policy": spec.params.get("x_match_policy", "shared"),
                "curves": curves,
            }
        # 对数变换不丢源曲线语义：多条 EDC 取对数后仍按能量轴判定翻转。
        source_kind = spec.params.get("comparison_kind")
        if source_kind:
            context["source_curve_kind"] = str(source_kind)
        x_axis_key = base_curve.get("x_axis_key") or SOURCE_KIND_AXIS_KEYS.get(
            str(source_kind)
        )
        if x_axis_key:
            context["x_axis_key"] = str(x_axis_key)
        if dynamic is not None:
            context["curve_metadata"] = copy.deepcopy(dynamic["curve_metadata"])
        return self._freeze_coord_metadata(spec, context)

    def _get_plugin_curve_context(self, spec):
        """插件分析结果页：数据完全来自结果快照，不重算、不依赖当前数据。

        这样即使之后换了数据或关了来源页，已生成的结果仍然可以查看与导出。
        """
        snapshot = self._normalize_curve_snapshot(spec.params.get("base_curve"))
        if snapshot is None:
            return None
        context = {
            "view": "1d",
            "x_data": snapshot["x_data"],
            "y_data": snapshot["y_data"],
            "title": spec.title,
            "xlabel": snapshot.get("xlabel") or "",
            "ylabel": "Intensity (a.u.)",
            "plugin_analysis": dict(spec.params.get("plugin_analysis") or {}),
        }
        if snapshot.get("x_axis_key"):
            context["x_axis_key"] = str(snapshot["x_axis_key"])
        return self._freeze_coord_metadata(spec, context)

    def _get_plugin_curves_context(self, spec):
        """插件曲线组结果页：上下文只来自登记时的快照，各自带标签。"""
        snapshot = normalize_curves(spec.params)
        if snapshot is None:
            return None
        return curves_context(spec.title, snapshot)

    def _get_plugin_map_context(self, spec):
        """插件二维结果页：自己的坐标、轴名与物理量，不读当前数据源。"""
        snapshot = normalize_map(spec.params)
        if snapshot is None:
            return None
        return map_context(spec.title, snapshot)

    @staticmethod
    def _compute_axis_second_derivative(
        data,
        coordinate_axis=None,
        derivative_axis=-1,
        threshold=0.0,
    ):
        """Return max(0, -d2I/dq2) along one selected array axis."""
        input_data = np.asarray(data)
        compute_dtype = (
            np.float32
            if input_data.dtype.kind == "f" and input_data.dtype.itemsize <= 4
            else np.float64
        )
        source = np.asarray(input_data, dtype=compute_dtype)
        if source.ndim == 0 or source.size == 0:
            return source.copy()

        axis_index = int(derivative_axis)
        if axis_index < 0:
            axis_index += source.ndim
        if axis_index < 0 or axis_index >= source.ndim:
            raise ValueError("Derivative axis is outside the source-data dimensions.")
        if source.shape[axis_index] < 3:
            return np.zeros_like(source)

        coordinate_values = (
            np.asarray(coordinate_axis, dtype=np.float64)
            if coordinate_axis is not None
            else None
        )
        if coordinate_values is not None:
            coordinate_values = np.ravel(coordinate_values)
        if (
            coordinate_values is None
            or coordinate_values.size != source.shape[axis_index]
            or not np.all(np.isfinite(coordinate_values))
        ):
            coordinate_values = np.arange(source.shape[axis_index], dtype=np.float64)
        else:
            coordinate_steps = np.diff(coordinate_values)
            if not (np.all(coordinate_steps > 0) or np.all(coordinate_steps < 0)):
                coordinate_values = np.arange(source.shape[axis_index], dtype=np.float64)

        first_derivative = np.gradient(
            source,
            coordinate_values,
            axis=axis_index,
            edge_order=2,
        )
        curvature = -np.gradient(
            first_derivative,
            coordinate_values,
            axis=axis_index,
            edge_order=2,
        )
        curvature[curvature < float(threshold)] = 0
        return curvature

    @staticmethod
    def _compute_energy_second_derivative(data_2d, energy_axis=None, threshold=0.0):
        """Return the energy-axis result for a (momentum, energy) image."""
        source = np.asarray(data_2d)
        if source.ndim != 2 or source.size == 0:
            return source.astype(np.float64, copy=True)
        return My3DAnalyzer._compute_axis_second_derivative(
            source,
            coordinate_axis=energy_axis,
            derivative_axis=1,
            threshold=threshold,
        )

    def _second_derivative_source_label(self, params):
        if params.get("source_view") == "3d":
            derivative_label = self._second_derivative_axis_label(params.get("derivative_axis"))
            return f"3D-{derivative_label}方向"
        if params.get("source_page_kind") == "home":
            axis_index = int(params.get("slice_axis", -1))
            axis_name = {0: "X切片", 1: "Y切片"}.get(axis_index, "切片")
            return f"{axis_name}"

        axis_index = int(params.get("axis_index", -1))
        axis_name = {0: "X轴积分", 1: "Y轴积分"}.get(axis_index, "坐标轴积分")
        return axis_name

    def _second_derivative_plot_label(self, params):
        if params.get("source_view") == "3d":
            derivative_label = self._second_derivative_axis_label(params.get("derivative_axis"))
            return f"3D-{derivative_label}"
        if params.get("source_page_kind") == "home":
            axis_index = int(params.get("slice_axis", -1))
            return {0: "X-slice", 1: "Y-slice"}.get(axis_index, "Slice")

        axis_index = int(params.get("axis_index", -1))
        return {0: "X-integral", 1: "Y-integral"}.get(axis_index, "Axis-integral")

    @staticmethod
    def _second_derivative_axis_label(axis_index):
        try:
            normalized_axis = int(axis_index)
        except (TypeError, ValueError):
            normalized_axis = -1
        return {0: "X", 1: "Y", 2: "E"}.get(normalized_axis, "Unknown")

    def _ask_second_derivative_axis(self):
        items = ["X 轴（Kx）", "Y 轴（Ky）", "E 轴（能量）"]
        dialog = QInputDialog(self)
        dialog.setWindowTitle("选择二阶导方向")
        dialog.setLabelText("请选择 3D 数据的求导方向：")
        dialog.setComboBoxItems(items)
        dialog.setComboBoxEditable(False)
        dialog.setTextValue(items[2])
        dialog.setStyleSheet(
            """
            QInputDialog {
                color: %(T1)s;
                background-color: %(BG3)s;
            }
            QInputDialog QLabel {
                color: %(T1)s;
                background-color: transparent;
            }
            QInputDialog QComboBox {
                color: palette(text);
                background-color: %(BG2)s;
                border: 1px solid %(BORD)s;
                border-radius: 4px;
                padding: 4px 8px;
            }
            QInputDialog QComboBox QAbstractItemView {
                color: palette(text);
                background-color: %(BG2)s;
                selection-color: palette(text);
                selection-background-color: %(BG4)s;
            }
            QInputDialog QPushButton {
                color: %(T1)s;
                background-color: %(BG4)s;
                border: 1px solid %(BORD)s;
                border-radius: 4px;
                min-width: 64px;
                padding: 4px 10px;
            }
            QInputDialog QPushButton:hover {
                background-color: %(BG3)s;
            }
            """ % {
                "T1": theme.TEXT_1,
                "BG2": theme.BG_2,
                "BG3": theme.BG_3,
                "BG4": theme.BG_4,
                "BORD": theme.BORDER_HEX,
            }
        )
        if dialog.exec_() != QInputDialog.Accepted:
            return None
        selected = dialog.textValue()
        return items.index(selected)

    def _get_cached_3d_second_derivative(
        self,
        raw_data,
        data_3d,
        coords,
        derivative_axis,
        source_signature,
        threshold=0.0,
    ):
        coordinate_key = {0: "X", 1: "Y", 2: "E"}[int(derivative_axis)]
        coordinate_values = np.asarray(coords[coordinate_key], dtype=np.float64)
        descriptor = scoped_descriptor_from_array(data_3d)
        if descriptor is not None and not descriptor.is_full:
            coordinate_values = coordinate_values[
                descriptor.spatial_slices[int(derivative_axis)]
            ]
        cache_key = (
            tuple(source_signature),
            round(float(self.rotation_angle), 2),
            int(derivative_axis),
            tuple(int(size) for size in data_3d.shape),
            coordinate_values.dtype.str,
            coordinate_values.tobytes(),
            round(float(threshold), 4),
        )
        cache = self._second_derivative_volume_cache
        raw_identity = self._raw_data_identity(raw_data)
        if (
            cache is not None
            and cache.get("raw_identity", self._raw_data_identity(cache.get("raw_data")))
            == raw_identity
            and cache.get("key") == cache_key
        ):
            cached = cache["data"]
            if descriptor is not None and not descriptor.is_full:
                return ScopedSpatialArray(cached, descriptor)
            return cached

        derivative = self._compute_axis_second_derivative(
            data_3d,
            coordinate_axis=coordinate_values,
            derivative_axis=derivative_axis,
            threshold=threshold,
        )
        self._second_derivative_volume_cache = {
            "raw_data": raw_data,
            "raw_identity": raw_identity,
            "key": cache_key,
            "data": derivative,
        }
        if descriptor is not None and not descriptor.is_full:
            return ScopedSpatialArray(derivative, descriptor)
        return derivative

    def _build_3d_second_derivative_context(self, raw_data, coords, params):
        t_low, t_up = self._time_indices_for_params(params, page_kind="second_derivative")
        data_3d = self._get_rotated_time_range(raw_data, t_low, t_up)
        source_signature = ("time_range", t_low, t_up)
        source_metadata = {
            "source_t_index": t_low,
            "source_t_indices": (t_low, t_up),
        }

        derivative_axis = int(params.get("derivative_axis", -1))
        if derivative_axis not in (0, 1, 2):
            return None
        sd_params = params.get("second_derivative_params") or {}
        derivative = self._get_cached_3d_second_derivative(
            raw_data,
            data_3d,
            coords,
            derivative_axis,
            source_signature,
            threshold=float(sd_params.get("threshold", 0.0)),
        )
        context = {
            "view": "3d",
            "data": derivative,
            "coords": coords,
            "clip_ranges": self._copy_state(params.get("clip_ranges")),
            "derivative_axis": derivative_axis,
            **source_metadata,
        }
        descriptor = scoped_descriptor_from_array(derivative)
        if descriptor is not None and not descriptor.is_full:
            context.update(
                {
                    "data_bounds": descriptor.spatial_bounds,
                    "full_shape": descriptor.full_shape[:3],
                    "include_zero": True,
                }
            )
        return context

    def _build_2d_second_derivative_source(self, raw_data, coords, params):
        source_kind = params.get("source_page_kind")
        compact_source_data = None
        compact_plot_bounds = None
        if source_kind == "home":
            t_low, t_up = self._time_indices_for_params(params, page_kind="second_derivative")
            data_3d = self._get_rotated_time_range(raw_data, t_low, t_up)
            slice_axis = int(params.get("slice_axis", -1))
            if slice_axis not in (0, 1):
                return None
            low = int(params.get("integral_low", params["slice_index"]))
            up = int(params.get("integral_up", params["slice_index"]))
            source_data = self._get_axis_integrated_data_from_raw(data_3d, slice_axis, low, up)
            source_slice_info = {
                "axis": slice_axis, "index": int(params["slice_index"]),
                "mode": "integral", "range": (low, up),
            }
            plot_axes = self._axis_plot_info(slice_axis)
            plot_bounds = {
                "x_low": 0,
                "x_up": max(int(source_data.shape[0]) - 1, 0),
                "y_low": 0,
                "y_up": max(int(source_data.shape[1]) - 1, 0),
            }
            descriptor = scoped_descriptor_from_array(data_3d)
            if descriptor is not None and not descriptor.is_full:
                local_range = descriptor.local_range(slice_axis, low, up)
                if local_range is not None:
                    compact_slices = [slice(None)] * 3
                    compact_slices[slice_axis] = slice(local_range[0], local_range[1] + 1)
                    compact_source_data = np.sum(
                        np.asarray(data_3d)[tuple(compact_slices)], axis=slice_axis,
                    )
                    axis_by_key = {"X": 0, "Y": 1, "E": 2}
                    compact_plot_bounds = {
                        "x_low": descriptor.axis_bounds(
                            axis_by_key[plot_axes["x_key"]]
                        )[0],
                        "x_up": descriptor.axis_bounds(
                            axis_by_key[plot_axes["x_key"]]
                        )[1],
                        "y_low": descriptor.axis_bounds(
                            axis_by_key[plot_axes["y_key"]]
                        )[0],
                        "y_up": descriptor.axis_bounds(
                            axis_by_key[plot_axes["y_key"]]
                        )[1],
                    }
        elif source_kind == "axis_integral":
            base_context = self._build_axis_like_context_from_params(
                raw_data, coords, params
            )
            if base_context is None:
                return None
            source_data = base_context["data"]
            source_slice_info = dict(base_context["slice_info"])
            plot_axes = dict(base_context["plot_axes"])
            plot_bounds = dict(base_context["plot_logical_bounds"])
            compact_source_data = base_context.get("compact_data")
            compact_plot_bounds = base_context.get("compact_plot_logical_bounds")
        else:
            return None

        return {
            "data": source_data,
            "slice_info": source_slice_info,
            "plot_axes": plot_axes,
            "plot_bounds": plot_bounds,
            "compact_data": compact_source_data,
            "compact_bounds": compact_plot_bounds,
        }

    def _build_frozen_second_derivative_context(self, coords, params):
        snapshot = params.get("derivative_source")
        if not isinstance(snapshot, dict):
            return None
        snapshot = copy.deepcopy(snapshot)
        if params.get("source_view") == "2d":
            source_params = snapshot.setdefault("params", {})
            if params.get("source_page_kind") == "home":
                slice_axis = int(params.get("slice_axis", -1))
                slice_index = int(params.get("slice_index", 0))
                low = int(params.get("integral_low", slice_index))
                up = int(params.get("integral_up", slice_index))
                source_params["home_slice_info"] = {
                    "axis": slice_axis,
                    "index": slice_index,
                    "mode": "integral",
                    "range": (low, up),
                }
            elif params.get("source_page_kind") == "axis_integral":
                for key in ("low", "up", "mid"):
                    value = params.get(f"integral_{key}")
                    if value is not None:
                        source_params[key] = int(value)
        t_low, t_up = self._time_indices_for_params(params, page_kind="second_derivative")
        time_interval = params.get("time_interval")
        source_raw, source_coords, source = self._compute_derived_source_context(
            snapshot, time_interval=time_interval
        )
        if source is None or source.get("crop_empty"):
            return None
        source_coords = source_coords or coords
        source_metadata = {
            "source_t_index": t_low,
            "source_t_indices": (t_low, t_up),
        }
        sd_params = params.get("second_derivative_params") or {}
        threshold = float(sd_params.get("threshold", 0.0))

        if params.get("source_view") == "3d":
            if source.get("view") != "3d":
                return None
            derivative_axis = int(params.get("derivative_axis", -1))
            if derivative_axis not in (0, 1, 2):
                return None
            data_3d = source["data"]
            if (
                scoped_descriptor_from_array(data_3d) is None
                and source.get("data_bounds") is not None
            ):
                full_shape = tuple(
                    int(np.asarray(source_coords[key]).size) for key in ("X", "Y", "E")
                ) + (int(np.asarray(source_coords["delay"]).size),)
                descriptor = DataScopeDescriptor(
                    "second_derivative_source", full_shape,
                    tuple(int(value) for value in source["data_bounds"]),
                )
                data_3d = ScopedSpatialArray(data_3d, descriptor)
            previous_rotation = self.rotation_angle
            try:
                self.rotation_angle = float(snapshot.get("rotation_angle", previous_rotation))
                derivative = self._get_cached_3d_second_derivative(
                    source_raw,
                    data_3d,
                    source_coords,
                    derivative_axis,
                    ("frozen_source", repr(snapshot), t_low, t_up),
                    threshold=threshold,
                )
            finally:
                self.rotation_angle = previous_rotation
            return dict(
                source,
                data=derivative,
                coords=source_coords,
                derivative_axis=derivative_axis,
                **source_metadata,
            )

        if source.get("view") != "2d":
            return None
        plot_axes = source.get("plot_axes") or {}
        if plot_axes.get("y_key") != "E":
            return None
        source_slice_info = dict(source.get("slice_info") or {})
        plot_bounds = source["plot_logical_bounds"]
        energy_low = int(plot_bounds["y_low"])
        energy_up = int(plot_bounds["y_up"])
        energy_axis = np.asarray(source_coords["E"], dtype=np.float64)[energy_low:energy_up + 1]
        derivative = self._compute_energy_second_derivative(
            source["data"], energy_axis=energy_axis, threshold=threshold
        )
        title = f"Energy Second Derivative - {self._second_derivative_plot_label(params)}"
        source_slice_info["title_override"] = title
        return dict(
            source,
            data=derivative,
            slice_info=source_slice_info,
            coords=source_coords,
            **source_metadata,
        )

    def _build_second_derivative_context_from_params(self, raw_data, coords, params):
        if raw_data is None or coords is None:
            return None
        if params.get("derivative_source") is not None:
            return self._build_frozen_second_derivative_context(coords, params)

        source_kind = params.get("source_page_kind")
        if params.get("source_view") == "3d" and source_kind == "home":
            return self._build_3d_second_derivative_context(raw_data, coords, params)
        return self._build_2d_second_derivative_context(raw_data, coords, params)

    def _build_2d_second_derivative_context(self, raw_data, coords, params):
        source = self._build_2d_second_derivative_source(raw_data, coords, params)
        if source is None:
            return None
        source_data = source["data"]
        source_slice_info = source["slice_info"]
        plot_axes = source["plot_axes"]
        plot_bounds = source["plot_bounds"]
        compact_source_data = source["compact_data"]
        compact_plot_bounds = source["compact_bounds"]

        slice_axis = int(source_slice_info.get("axis", -1))
        if slice_axis not in (0, 1):
            return None

        derivative_source = (
            np.asarray(compact_source_data)
            if compact_source_data is not None
            else source_data
        )
        derivative_bounds = compact_plot_bounds or plot_bounds
        energy_low = int(derivative_bounds["y_low"])
        energy_up = int(derivative_bounds["y_up"])
        energy_axis = np.asarray(coords[plot_axes["y_key"]], dtype=np.float64)[energy_low:energy_up + 1]

        sd_params = params.get("second_derivative_params") or {}
        threshold = float(sd_params.get("threshold", 0.0))

        derivative = self._compute_energy_second_derivative(
            derivative_source,
            energy_axis=energy_axis,
            threshold=threshold,
        )

        if compact_source_data is not None and compact_plot_bounds is not None:
            embedded = np.zeros_like(source_data, dtype=np.asarray(derivative).dtype)
            x_offset = int(compact_plot_bounds["x_low"]) - int(plot_bounds["x_low"])
            y_offset = int(compact_plot_bounds["y_low"]) - int(plot_bounds["y_low"])
            embedded[
                x_offset : x_offset + derivative.shape[0],
                y_offset : y_offset + derivative.shape[1],
            ] = derivative
            derivative = embedded
        title = f"Energy Second Derivative - {self._second_derivative_plot_label(params)}"
        source_slice_info["title_override"] = title
        return {
            "view": "2d",
            "data": derivative,
            "slice_info": source_slice_info,
            "coords": coords,
            "plot_axes": plot_axes,
            "plot_logical_bounds": plot_bounds,
        }

    def _get_second_derivative_context(self, spec, raw_data, coords):
        return self._build_second_derivative_context_from_params(raw_data, coords, spec.params)

    def _get_axis_integral_context(self, spec, raw_data, coords):
        return self._build_axis_integral_base_context(spec, raw_data, coords)

    def _get_axis_integral_crop_context(self, spec, raw_data, coords):
        context = self._build_axis_integral_base_context(spec, raw_data, coords)
        if context is None:
            return None
        rect = (spec.params.get("crop_base_rect") if spec.params.get("crop_regions")
                else self._axis_crop_rect_from_params(spec.params))
        return self._apply_axis_crop_to_context(context, rect)

    def _crop_rect_title_suffix(self, params):
        """矩形裁剪的标题后缀：``, kx a~b, E c~d``；无裁剪时为空串。

        原先只服务于 EDC 瀑布图，现在能量 DOS、二阶导等复用同一份逻辑；
        具体显示文本由插件自己的自动标题决定，这里只覆盖宿主内的页面标题。
        """
        crop_rect = self._axis_crop_rect_from_params(params)
        if crop_rect is None:
            return ""

        axis_index = int(params.get("axis_index", -1))
        axis_info = self._integral_momentum_axis_info(axis_index)
        if axis_info is None:
            return ""

        k_low = self._format_filename_number(self.core.logical_to_physical(axis_info["k_axis_key"], crop_rect["x_low"]))
        k_up = self._format_filename_number(self.core.logical_to_physical(axis_info["k_axis_key"], crop_rect["x_up"]))
        e_low = self._format_filename_number(self.core.logical_to_physical("E", crop_rect["y_low"]))
        e_up = self._format_filename_number(self.core.logical_to_physical("E", crop_rect["y_up"]))
        return f", {axis_info['k_axis_label']} {k_low}~{k_up}, E {e_low}~{e_up}"

    def _compute_render_context(self, spec):
        context = self._compute_base_render_context(spec)
        if context is None:
            return None
        regions = list(spec.params.get("crop_regions", ()))
        if spec.params.get("derivative_source") is not None:
            regions = []
        slice_info = spec.params.get("home_slice_info") or {}
        if (
            spec.page_kind == "home" and slice_info.get("mode") == "integral"
            and regions and regions[0].get("view") == "3d"
        ):
            first = regions.pop(0)
            axis_index = int(slice_info["axis"])
            remaining = [index for index in range(3) if index != axis_index]
            bounds = tuple(value for index in remaining for value in first["bounds"][2 * index:2 * index + 2])
            first_logical = first.get("logical_bounds") or ()
            logical_bounds = None
            if len(first_logical) == 6:
                logical_bounds = tuple(
                    value for index in remaining
                    for value in first_logical[2 * index:2 * index + 2]
                )
            selection = CropSelection(
                "2d", tuple(("X", "Y", "E")[index] for index in remaining), bounds,
                bool(first.get("e_flip")), str(first.get("operation", "crop")),
                rotation_angle=first.get("rotation_angle"),
                logical_bounds=logical_bounds,
            )
            regions.insert(0, selection.to_dict())
        rotation_angle = float(context.get(
            "rotation_angle", self._rotation_angle_for_spec(spec)
        ) or 0.0)
        return apply_crop_regions(context, regions, rotation_angle=rotation_angle)

    def _get_derived_render_context(self, spec):
        """派生结果页的渲染上下文：由插件同步计算，宿主负责缓存与回退。"""
        saved = spec.params.get("_restored_result")
        if saved and not self._time_page_editable(spec):
            return self._recipe_derived_context(spec, saved)
        session = self._plugin_session()
        if session is None:
            raise ValueError("插件系统未初始化，无法计算派生结果。")
        return session.derived_render_context(spec)

    def _value_label_for_spec(self, spec) -> str:
        """色条上显示的物理量：数据源声明了量名与单位时用它，否则是默认的强度。"""
        try:
            manager = self.__dict__.get("source_manager")
            session = self._session_for_page(spec.page_id) if manager is not None else None
            if session is not None and not manager.is_active(session.session_id):
                core = (session.state or {}).get("core")
            else:
                core = self.__dict__.get("core")
            return str(getattr(core, "quantity_label", "") or "") or VisualEngine.COLORBAR_TITLE
        except Exception:
            return VisualEngine.COLORBAR_TITLE

    def _compute_base_render_context(self, spec):
        VisualEngine.COLORBAR_LABEL = self._value_label_for_spec(spec)
        if spec.page_kind == "control_panel":
            return {"view": "config"}
        if spec.page_kind == self.COMPARISON_PAGE_KIND:
            return self._get_curve_comparison_context(spec)
        if spec.page_kind == self.LOG_1D_PAGE_KIND:
            return self._get_log_curve_context(spec)
        if spec.page_kind == self.PLUGIN_CURVE_PAGE_KIND:
            return self._get_plugin_curve_context(spec)
        if spec.page_kind == self.PLUGIN_CURVES_PAGE_KIND:
            return self._get_plugin_curves_context(spec)
        if spec.page_kind == self.PLUGIN_MAP_PAGE_KIND:
            return self._get_plugin_map_context(spec)
        if spec.page_kind == "edc_curve" and spec.params.get("base_curve") is not None:
            return self._get_edc_curve_context(spec, None, None)

        raw_data, coords = self._get_display_state_for_spec(spec)
        if raw_data is None or coords is None:
            return None

        if spec.page_kind == "home":
            return self._get_home_render_context(spec, raw_data, coords)
        if spec.page_kind == "axis_integral":
            return self._get_axis_integral_context(spec, raw_data, coords)
        if spec.page_kind == "axis_integral_crop":
            return self._get_axis_integral_crop_context(spec, raw_data, coords)
        if spec.page_kind == self.PATH_SLICE_PAGE_KIND:
            return PathSliceController.for_window(self).compute_context(spec)
        if spec.page_kind == "slice_dos":
            return self._get_slice_dos_context(spec, raw_data, coords)
        if spec.page_kind == "energy_dos":
            return self._get_energy_dos_context(spec, raw_data, coords)
        if spec.page_kind == self.PLUGIN_DERIVED_PAGE_KIND:
            return self._get_derived_render_context(spec)
        if spec.page_kind == "edc_curve":
            return self._get_edc_curve_context(spec, raw_data, coords)
        if spec.page_kind == "second_derivative":
            return self._get_second_derivative_context(spec, raw_data, coords)
        return self._get_home_render_context(spec, raw_data, coords)

    @staticmethod
    def _display_title_for_1d_plot(title):
        title = str(title or "")
        if title.startswith("EDC Curve [") and title.endswith("]"):
            return title.replace(" [", "\n[", 1)
        return title

    def _apply_1d_plot_layout(self, *, compact_title=False):
        try:
            self.fig.tight_layout(pad=1.8 if compact_title else 1.5)
        except Exception:
            pass

        params = self.fig.subplotpars
        left = min(max(params.left, 0.16), 0.30)
        bottom = min(max(params.bottom, 0.16), 0.28)
        right = max(min(params.right, 0.96), left + 0.35)
        top_limit = 0.82 if compact_title else 0.88
        top = max(min(params.top, top_limit), bottom + 0.35)
        self.fig.subplots_adjust(left=left, right=right, bottom=bottom, top=top)

    @staticmethod
    def _set_plot_axis_inverted(axes, which, inverted):
        """按目标方向设置已自动缩放的轴，重复调用不改变方向。"""
        if which == "x":
            low, high = axes.get_xlim()
        else:
            low, high = axes.get_ylim()
        low, high = sorted((low, high))
        if low == high:
            return
        if inverted:
            low, high = high, low
        if which == "x":
            axes.set_xlim(low, high)
        else:
            axes.set_ylim(low, high)

    def _style_1d_axes(self, context, *, ylabel):
        # 复用同一个 ax_2d：2D 页拖过轴标题留下的显式位置在这里必须清掉。
        VisualEngine.reset_2d_axis_labels(self.ax_2d)
        display_title = self._display_title_for_1d_plot(context["title"])
        self.ax_2d.set_facecolor(theme.CANVAS_BG)
        for spine in self.ax_2d.spines.values():
            spine.set_color(theme.BORDER_HEX)
        self.ax_2d.set_axisbelow(True)
        self.ax_2d.grid(True, color=theme.BORDER_HEX, linewidth=0.6, alpha=0.35)
        self.ax_2d.set_title(display_title, color=theme.TEXT_1, fontsize=11, pad=12,
                             fontfamily=theme.MPL_FONT_FAMILIES)
        self.ax_2d.set_xlabel(context["xlabel"], color=theme.TEXT_1,
                              fontfamily=theme.MPL_FONT_FAMILIES)
        self.ax_2d.set_ylabel(ylabel, color=theme.TEXT_1,
                              fontfamily=theme.MPL_FONT_FAMILIES)
        self.ax_2d.tick_params(colors=theme.TEXT_2, labelsize=9)
        return display_title

    def _result_1d_model_for_context(self, context, spec=None, **kwargs):
        """1D 上下文的唯一规范模型；已是模型时原样返回（轻量调用传 dict 也可）。"""
        if isinstance(context, Result1DModel):
            return context
        if not isinstance(context, dict) or context.get("view") not in {
            "1d", "1d_comparison",
        }:
            return None
        if spec is None:
            workspace = self.__dict__.get("left_workspace")
            getter = getattr(workspace, "current_spec", None)
            spec = getter() if callable(getter) else None
        core = self.__dict__.get("core")
        params = dict(getattr(spec, "params", None) or {})
        # 该页冻结的坐标来源优先于当前活动源；两者都没有时回退原标签。
        sources = context.get("source_coord_sources") or params.get(
            "source_coord_sources"
        )
        units = context.get("source_coord_units") or params.get("source_coord_units")
        if sources is None:
            sources = (
                dict(getattr(core, "coord_sources", {}) or {})
                if core is not None else None
            )
            units = (
                dict(getattr(core, "coord_units", {}) or {})
                if core is not None else None
            )
        kwargs.setdefault("display_e_flip", bool(context.get("display_e_flip")))
        return build_result_1d_model(
            spec,
            context,
            coord_sources=sources,
            coord_units=units,
            axis_assignment=getattr(core, "axis_assignment", None),
            **kwargs,
        )

    def _render_1d_plot(self, context, spec=None):
        model = self._result_1d_model_for_context(context, spec)
        if model is None or not model.curves:
            return
        VisualEngine.clear_2d_colorbar(self.ax_2d)
        curve = model.curves[0]
        x_data, y_data = ascending_xy(curve.x_raw, curve.y_raw)
        line = getattr(self.ax_2d, "_arpes_line", None)
        can_update = (
            line is not None
            and getattr(line, "axes", None) is self.ax_2d
            and line in self.ax_2d.lines
            and len(self.ax_2d.lines) == 1
            and not self.ax_2d.images
        )
        if can_update:
            self._set_plot_axis_inverted(self.ax_2d, "x", False)
            self.ax_2d.set_autoscalex_on(True)
            line.set_data(x_data, y_data)
            self.ax_2d.relim()
            self.ax_2d.autoscale_view()
        else:
            self.ax_2d.clear()
            line, = self.ax_2d.plot(x_data, y_data, color=theme.ACCENT, linewidth=2)
        self.ax_2d._arpes_line = line
        display_title = self._style_1d_axes(
            {"title": model.title, "xlabel": model.xlabel}, ylabel=model.ylabel
        )
        self.ax_2d.margins(x=0.02, y=0.08)
        # E 轴翻转只换显示方向：曲线数据和坐标不动，刻度跟着一起镜像。
        self._set_plot_axis_inverted(self.ax_2d, "x", model.flip_x)
        self._apply_1d_plot_layout(compact_title=display_title != str(model.title))
        self.canvas_2d.draw_idle()

    def _render_1d_comparison_plot(self, context, spec=None):
        model = self._result_1d_model_for_context(context, spec)
        if model is None:
            return
        VisualEngine.clear_2d_colorbar(self.ax_2d)
        self.ax_2d.clear()
        self.ax_2d._arpes_line = None

        colors = theme.CURVE_PALETTE
        linestyles = ["-", "--", "-.", ":"]
        for idx, curve in enumerate(model.curves):
            x_data, y_data = ascending_xy(curve.x_raw, curve.y_raw)
            label = curve.label or f"Curve {idx + 1}"
            # 比较页把第一条当基准；插件曲线组里每条都是独立结果，不贴基准前缀。
            if idx == 0 and not context.get("curve_group"):
                label = f"基准 - {label}"
            self.ax_2d.plot(
                x_data,
                y_data,
                color=colors[idx % len(colors)],
                linestyle=linestyles[(idx // len(colors)) % len(linestyles)],
                linewidth=2.0 if idx == 0 else 1.8,
                label=label,
            )

        self._style_1d_axes(
            {"title": model.title, "xlabel": model.xlabel}, ylabel=model.ylabel
        )
        legend = self.ax_2d.legend(facecolor=theme.BG_3, edgecolor=theme.BORDER_HEX, fontsize=8)
        if legend is not None:
            for text in legend.get_texts():
                text.set_color(theme.TEXT_1)
        self.ax_2d.margins(x=0.02, y=0.08)
        self._set_plot_axis_inverted(self.ax_2d, "x", model.flip_x)
        self._apply_1d_plot_layout(compact_title=False)
        self.canvas_2d.draw()

    def _render_plugin_map_plot(self, context, spec=None):
        """插件二维结果页：自己的坐标轴、轴名与色条（物理量及其单位）。

        NaN 是声明过的缺失点：画布上留空，不当作零值。色条标题取自页面的
        value_label / value_unit，没有声明时不会默认写成「强度」。
        """
        from bandscope.exporting.publication_renderers import build_display_cmap, compute_level_info
        from bandscope.rendering.path_slice import axis_edges

        VisualEngine.clear_2d_colorbar(self.ax_2d)
        self.ax_2d.clear()
        self.ax_2d._arpes_line = None
        VisualEngine.reset_2d_axis_labels(self.ax_2d)
        self.ax_2d.set_facecolor(theme.CANVAS_BG)
        for spine in self.ax_2d.spines.values():
            spine.set_color(theme.BORDER_HEX)
        self.ax_2d.set_axisbelow(True)
        self.ax_2d.grid(False)

        data = np.asarray(context["data"], dtype=np.float64)
        x = np.asarray(context["x"], dtype=np.float64)
        y = np.asarray(context["y"], dtype=np.float64)
        self.ax_2d.set_title(
            str(context["title"]), color=theme.TEXT_1, fontsize=11, pad=12,
            fontfamily=theme.MPL_FONT_FAMILIES,
        )
        self.ax_2d.set_xlabel(
            str(context["xlabel"]), color=theme.TEXT_1, fontfamily=theme.MPL_FONT_FAMILIES
        )
        self.ax_2d.set_ylabel(
            str(context["ylabel"]), color=theme.TEXT_1, fontfamily=theme.MPL_FONT_FAMILIES
        )
        self.ax_2d.tick_params(colors=theme.TEXT_2, labelsize=9)
        finite = data[np.isfinite(data)]
        if not finite.size or x.size < 2 or y.size < 2:
            self.canvas_2d.draw_idle()
            return
        level_info = compute_level_info(data, self._get_display_levels())
        cmap = build_display_cmap(self.page_render.get_selected_cmap(), level_info)
        # data[x_index, y_index]：pcolormesh 的 C[i, j] 对应 (Y[i], X[j])，因此转置。
        mesh = self.ax_2d.pcolormesh(
            axis_edges(x), axis_edges(y), data.T, shading="flat", cmap=cmap,
            vmin=float(level_info["black_value"]), vmax=float(level_info["white_value"]),
        )
        self.ax_2d.set_xlim(float(x[0]), float(x[-1]))
        self.ax_2d.set_ylim(float(y[0]), float(y[-1]))
        colorbar_ax = self.ax_2d.inset_axes([1.02, 0.0, 0.04, 1.0])
        colorbar_ax._arpes_colorbar_axis = True
        colorbar = self.fig.colorbar(mesh, cax=colorbar_ax)
        colorbar.set_label(
            value_label_text(
                {"value_label": context["value_label"], "value_unit": context["value_unit"]}
            ),
            color=theme.TEXT_1,
            fontfamily=theme.MPL_FONT_FAMILIES,
            fontsize=9,
        )
        colorbar.ax.tick_params(colors=theme.TEXT_2, labelsize=8)
        self.ax_2d._arpes_colorbar = colorbar
        self.ax_2d._arpes_colorbar_ax = colorbar_ax
        self._apply_1d_plot_layout(compact_title=False)
        self.canvas_2d.draw_idle()

    def _render_waterfall_plot(self, context):
        VisualEngine.clear_2d_colorbar(self.ax_2d)
        self.ax_2d.clear()
        self.ax_2d._arpes_line = None
        self.ax_2d.set_facecolor(theme.CANVAS_BG)
        for spine in self.ax_2d.spines.values():
            spine.set_color(theme.BORDER_HEX)

        energy_axis = np.asarray(context["energy_axis"], dtype=np.float64)
        curves = np.asarray(context["curves"], dtype=np.float64)
        if energy_axis.size > 1 and float(energy_axis[0]) > float(energy_axis[-1]):
            energy_axis = np.flip(energy_axis, axis=0)
            curves = np.flip(curves, axis=1)
        k_values = np.asarray(context["k_values"], dtype=np.float64)
        offset_step = float(context.get("offset_step", 1.2))
        xaxis_transform = self.ax_2d.get_xaxis_transform()

        offsets = waterfall_offsets(context)
        for idx, curve in enumerate(curves):
            offset = float(offsets[idx])
            if not np.any(np.isfinite(curve)):
                continue
            self.ax_2d.plot(curve + offset, energy_axis, color=theme.ACCENT, linewidth=1.5)
            self.ax_2d.text(
                offset + 0.5,
                1.03,
                f"{k_values[idx]:.2f}",
                color=theme.TEXT_1,
                fontsize=8,
                ha="center",
                va="bottom",
                transform=xaxis_transform,
                clip_on=False,
            )

        title = str(context["title"])
        if context.get("stale_error"):
            # 参数无效时保留上次成功结果，并在标题上明确标注，不静默换成空图。
            title = f"{title}  ⚠ 当前参数无法计算，显示上次成功结果"
        self.ax_2d.set_title(title, color=theme.TEXT_1, pad=28)
        VisualEngine.reset_2d_axis_labels(self.ax_2d)
        self.ax_2d.set_xlabel(context["xlabel"], color=theme.TEXT_1)
        self.ax_2d.set_ylabel(context["ylabel"], color=theme.TEXT_1)
        self.ax_2d.tick_params(colors=theme.TEXT_2)
        self.ax_2d.set_xlim(-0.1, max(1.25, (len(curves) - 1) * offset_step + 1.1))
        if context.get("display_e_flip"):
            # 瀑布图的 E 在纵轴：只反向显示方向，能量轴与采样保持原始排列。
            self._set_plot_axis_inverted(self.ax_2d, "y", True)
        self._apply_1d_plot_layout(compact_title=False)
        self.canvas_2d.draw()

    def _page_activation_switched_view(self) -> bool:
        """这次页面激活是否伴随视图切换（已经走过失焦钩子）。"""
        workspace = self.__dict__.get("left_workspace")
        return bool(getattr(workspace, "activation_view_switched", False))

    def _exit_box_tools_for_page_switch(self):
        """同一个视图换到另一页：裁剪 / 框选工具自动退回 none。

        不走 _set_canvas_box_mode（它会重画盒框并多渲染一次）：只停用两个控制器、
        收起浮窗、同步按钮置灰，并把这个视图记住的工具模式与浮窗显隐复位；旧页已
        保存的选区条目留在 PageSelections 里不动。
        """
        for name in ("crop_controller", "selection_controller"):
            controller = self.__dict__.get(name)
            if controller is not None:
                controller.deactivate()
        sync_buttons = getattr(self, "_sync_box_tool_buttons", None)
        if callable(sync_buttons):
            sync_buttons("none")
        surfaces = self.__dict__.get("_active_surfaces")
        interaction = getattr(surfaces, "interaction", None) if surfaces is not None else None
        if interaction is None:
            return
        interaction.active_box_mode = "none"
        interaction.box_click_press = None
        for prefix in ("crop", "selection"):
            setattr(interaction, f"{prefix}_popup_visible", False)
            setattr(interaction, f"{prefix}_popup_position", None)

    def global_refresh(self):
        self.request_refresh(RefreshCause.PAGE_ACTIVATION, RenderQuality.EXACT, immediate=True)

    def on_result_page_activated(self, page_id):
        self.canvas_tool_overlay.close_rotation_panel()
        self._clear_enhancement_interaction()
        self.crop_controller.popup.hide()
        self.selection_controller.popup.hide()
        self._clear_axis_crop_interaction(redraw=False)
        self._reset_axis_title_interaction()
        self._clear_interactive_box()
        previous_page_id = self.active_page_spec.page_id if self.active_page_spec is not None else None
        if previous_page_id is not None and previous_page_id != page_id:
            self.refresh_coordinator.cancel_page(previous_page_id)
        # 增强 ROI 与显示统计都按发起时的目标算：切页后一律作废，晚到结果既不向
        # 新页发起刷新，也不把新页的精确帧卡在「还在算」。
        self._invalidate_enhancement_roi()
        self._invalidate_display_statistics()
        # 旧页面要按它失焦前那套工具条的状态落盘（见 _capture_control_state）。
        self.__dict__["_use_blurred_image_state"] = True
        self._persist_active_page_state()
        self.__dict__.pop("_use_blurred_image_state", None)
        spec = self.left_workspace.page_by_id(page_id)
        if spec is None:
            self.canvas_tool_overlay.close_selection_panel()
            return

        if spec.page_kind in {"control_panel", self.PATH_SLICE_PAGE_KIND}:
            self.canvas_tool_overlay.close_selection_panel()
        self.active_page_spec = spec
        path_controller = self._path_slices()
        if path_controller is not None:
            path_controller.on_page_activated(spec)
        if (
            previous_page_id is not None
            and previous_page_id != page_id
            and not self._page_activation_switched_view()
        ):
            self._exit_box_tools_for_page_switch()
        self._activate_crop_context(spec, None)
        if spec.page_kind != "control_panel":
            self.last_visual_page_id = spec.page_id
        self._sync_controls_from_page(spec)
        # 轴向与区间状态在页面自己的参数里：控件恢复之后再绑定，避免用上一页
        # 的区间覆盖这一页。
        self._bind_axis_interval(spec)
        self._bind_time_interval(spec)
        self._arm_page_transition(spec)
        self._request_scope_denoise_if_needed(spec)
        self.global_refresh()
        self._update_screenshot_tooltip()

    def _is_crop_derivative_of(self, previous, spec) -> bool:
        """上一页是否是本页的裁剪 / 裁空派生页；吸回只在这一种回退上播。"""
        if previous is None or spec is None:
            return False
        if getattr(previous, "source_page_id", None) != getattr(spec, "page_id", None):
            return False
        params = getattr(previous, "params", None) or {}
        return bool(
            params.get("crop_regions")
            or params.get("clip_ranges")
            or params.get("precise_logical_bounds")
        )

    def _arm_page_transition(self, spec) -> None:
        """页面激活时落待播过渡载荷：同源任意两张 3D 页都可以播过渡。

        装弹时只捕获上一页的 ``other`` 与 ``outgoing``，方向留到新页首帧渲染后由
        宿主用体素差集自动分派（``kind="auto"``）：只少不多 → 退场，只多不少 →
        吸回，又少又多（兄弟裁剪页互切）→ 双向。

        平铺多视图点击已打开的视图、拖入新建视图与批量重渲染都不是真正的换页：
        上一 3D 页取「活动视图自己的 last_3d_spec」，与新页相同或为空就不装弹。
        放大模式先用 ``_on_view_about_to_blur`` 预捕获的旧视图快照。
        同页已有的待播载荷（裁剪 / 裁空创建时落下的退场）原样保留。
        """
        if self.__dict__.get("_view_bulk_refresh"):
            # 批量重渲染逐个激活视图：既不是用户切页，也不能让动画与刷新互抢。
            self._pending_volume_transition = None
            self._pending_volume_migration = None
            self.__dict__.pop("_blurred_zoom_source", None)
            return
        # 迁移载荷只属于它自己的新页：激活别的页说明这次裁剪已经翻过去了。
        migration = self.__dict__.get("_pending_volume_migration")
        if migration is not None and str(migration.get("page_id", "")) != str(
            getattr(spec, "page_id", "")
        ):
            self._pending_volume_migration = None
        pending = self.__dict__.get("_pending_volume_transition")
        if (
            pending is not None
            and spec is not None
            and str(pending.get("page_id", "")) == str(getattr(spec, "page_id", ""))
        ):
            # 裁剪创建时已落好同页载荷并自带 outgoing：失焦预捕获已被它取代。
            self.__dict__.pop("_blurred_zoom_source", None)
            return
        self._pending_volume_transition = None
        blurred = self.__dict__.pop("_blurred_zoom_source", None)
        if spec is None:
            return
        previous = None
        previous_context = None
        outgoing = None
        if self._view_is_zoomed() and isinstance(blurred, dict):
            candidate = blurred.get("spec")
            if candidate is not None and str(
                getattr(candidate, "page_id", "")
            ) != str(getattr(spec, "page_id", "")):
                previous = candidate
                previous_context = blurred.get("context")
                outgoing = blurred.get("outgoing")
        if previous is None:
            surfaces = getattr(self, "active_surfaces", None)
            if surfaces is not None:
                # 有渲染面时只认这个视图自己的上一次 3D 页；新视图没有就是没有，
                # 不能回退到窗口级 last_3d_spec，否则拖入新视图会误触发过渡。
                previous = getattr(surfaces, "last_3d_spec", None)
            else:
                previous = self.__dict__.get("_last_3d_spec")
            if previous is not None and str(
                getattr(previous, "page_id", "")
            ) == str(getattr(spec, "page_id", "")):
                previous = None
        if previous is None:
            return
        self._arm_auto_transition(
            spec, previous=previous, previous_context=previous_context, outgoing=outgoing
        )

    def _transition_same_source(self, previous, spec) -> bool:
        """两页是否属于当前活动数据源：同一页面表里的两条 3D 页。

        真实宿主用 ``left_workspace.page_by_id`` 判定——页面表只装当前数据源的页面，
        跨源分组副本不在其中。测试替身没有页面表时退回来源页字段：直接父子或共享
        同一个来源页（兄弟裁剪页）都算同源；互不相干的页面不装弹。
        """
        if previous is None or spec is None:
            return False
        previous_id = str(getattr(previous, "page_id", "") or "")
        page_id = str(getattr(spec, "page_id", "") or "")
        if not previous_id or not page_id or previous_id == page_id:
            return False
        try:
            workspace = self.left_workspace
        except Exception:
            workspace = None
        getter = getattr(workspace, "page_by_id", None) if workspace is not None else None
        if callable(getter):
            try:
                return getter(previous_id) is not None and getter(page_id) is not None
            except Exception:
                return False
        previous_source = getattr(previous, "source_page_id", None)
        page_source = getattr(spec, "source_page_id", None)
        if previous_source is not None and str(previous_source) == page_id:
            return True
        if page_source is not None and str(page_source) == previous_id:
            return True
        return (
            previous_source is not None
            and page_source is not None
            and str(previous_source) == str(page_source)
        )

    def _arm_auto_transition(self, spec, *, previous=None, previous_context=None,
                             outgoing=None) -> bool:
        """同源任意两张 3D 页：装弹时只捕获上一页，方向留给新页首帧判定。

        与旧的 ``_arm_enter_transition`` / ``_arm_exit_transition`` 的差别是判定不再
        依赖裁剪派生关系：父↔子、祖先↔后代、兄弟裁剪页互切走同一条载荷。载荷仍带
        ``page_id`` 与上一页 ``other``，显示数组快照在换页前取走。
        """
        pending = self.__dict__.get("_pending_volume_transition")
        if (
            pending is not None
            and spec is not None
            and str(pending.get("page_id", "")) == str(getattr(spec, "page_id", ""))
        ):
            return False
        self._pending_volume_transition = None
        if spec is None or previous is None:
            return False
        if not self._transition_same_source(previous, spec):
            return False
        if not isinstance(previous_context, dict):
            try:
                previous_context = self._compute_render_context(previous)
            except Exception:
                previous_context = None
        if not isinstance(previous_context, dict) or previous_context.get("view") != "3d":
            return False
        payload = {
            "kind": "auto",
            "page_id": spec.page_id,
            "other": transition_other_context(previous, previous_context),
        }
        if outgoing is not None:
            payload["outgoing"] = outgoing
        self._pending_volume_transition = payload
        if outgoing is None:
            # 落载荷时上一页还在屏上：先取显示数组，渲染时再取只是兜底。
            self._capture_pending_transition_display(previous=previous)
        return True

    def _previous_transition_spec(self):
        """兼容旧调用：没有显式传入时按窗口级记录取上一 3D 页。"""
        return self.__dict__.get("_last_3d_spec")

    def _arm_enter_transition(self, spec, *, previous=None, previous_context=None, outgoing=None) -> bool:
        """切回未裁剪的来源页时落待播载荷：新出现的体素稍后被吸回并点亮。

        裁剪 / 裁空在 ``add_page`` 之前就为新页落下了退场载荷；激活这一页时不能把它清掉，
        否则退场永远不会播放。返回是否落下了载荷。
        """
        pending = self.__dict__.get("_pending_volume_transition")
        if (
            pending is not None
            and spec is not None
            and str(pending.get("page_id", "")) == str(getattr(spec, "page_id", ""))
        ):
            return False
        self._pending_volume_transition = None
        if previous is None:
            previous = self._previous_transition_spec()
        if spec is None or not self._is_crop_derivative_of(previous, spec):
            return False
        if not isinstance(previous_context, dict):
            try:
                previous_context = self._compute_render_context(previous)
            except Exception:
                previous_context = None
        if not isinstance(previous_context, dict) or previous_context.get("view") != "3d":
            return False
        payload = {
            "kind": "enter",
            "page_id": spec.page_id,
            "other": transition_other_context(previous, previous_context),
        }
        if outgoing is not None:
            payload["outgoing"] = outgoing
        self._pending_volume_transition = payload
        if outgoing is None:
            # 落载荷时上一页还在屏上：先取显示数组，渲染时再取只是兜底。
            self._capture_pending_transition_display(previous=previous)
        return True

    def _arm_exit_transition(self, spec, *, previous=None, previous_context=None, outgoing=None) -> bool:
        """切到上一页的裁剪 / 裁空派生页时落待播载荷：被去掉的体素稍后散出视野外。

        与 :meth:`_arm_enter_transition` 对称：只认直接父子关系，两侧都必须是三维视图。
        返回是否落下了载荷。
        """
        pending = self.__dict__.get("_pending_volume_transition")
        if (
            pending is not None
            and spec is not None
            and str(pending.get("page_id", "")) == str(getattr(spec, "page_id", ""))
        ):
            return False
        self._pending_volume_transition = None
        if previous is None:
            previous = self._previous_transition_spec()
        if spec is None or not self._is_crop_derivative_of(spec, previous):
            return False
        if not isinstance(previous_context, dict):
            try:
                previous_context = self._compute_render_context(previous)
            except Exception:
                previous_context = None
        if not isinstance(previous_context, dict) or previous_context.get("view") != "3d":
            return False
        payload = {
            "kind": "exit",
            "page_id": spec.page_id,
            "other": transition_other_context(previous, previous_context),
        }
        if outgoing is not None:
            payload["outgoing"] = outgoing
        self._pending_volume_transition = payload
        if outgoing is None:
            # 落载荷时上一页还在屏上：先取显示数组，渲染时再取只是兜底。
            self._capture_pending_transition_display(previous=previous)
        return True

    def _capture_pending_transition_display(self, *, previous=None, volume_session=None) -> None:
        """把上一页的显示数组快照进待播载荷；实现见裁剪混入里的模块级函数。"""
        capture_pending_transition_display(
            self, spec=previous, volume_session=volume_session
        )

    def _drop_pending_transition_for(self, spec) -> None:
        """非三维视图 / 空裁剪不播动画：把这一页的待播载荷（含迁移）连同快照丢掉。"""
        page_id = "" if spec is None else str(getattr(spec, "page_id", ""))
        payload = self.__dict__.get("_pending_volume_transition")
        if payload is not None and str(payload.get("page_id", "")) == page_id:
            self._pending_volume_transition = None
        migration = self.__dict__.get("_pending_volume_migration")
        if migration is not None and str(migration.get("page_id", "")) == page_id:
            self._pending_volume_migration = None

    # ------------------------------------------------------------------
    # 双视图定向迁移（平铺多视图：V1 掏空流出 → V2 空白涌入点亮 → V1 长回）
    # ------------------------------------------------------------------
    def _cancel_volume_migration(self) -> None:
        """让插件会话成对收尾正在播放的双视图迁移；没有会话时静默跳过。"""
        session = self._plugin_session()
        cancel = getattr(session, "cancel_volume_migration", None) if session is not None else None
        if not callable(cancel):
            return
        try:
            cancel()
        except Exception as exc:
            print(f"Volume migration cancel failed: {type(exc).__name__}: {exc}")

    @staticmethod
    def _plotter_aspect(plotter) -> float:
        """画布视口的宽高比（VTK 的视口尺寸）；拿不到时按正方形处理。"""
        renderer = getattr(plotter, "renderer", None)
        getter = getattr(renderer, "GetSize", None)
        size = None
        try:
            if callable(getter):
                size = getter()
            if size is None:
                size = getattr(plotter, "window_size", None) or getattr(plotter, "size", None)
            width, height = int(size[0]), int(size[1])
            if width > 0 and height > 0:
                return float(width) / float(height)
        except Exception:
            pass
        return 1.0

    @classmethod
    def _camera_flow_geometry(cls, plotter, center, half_diagonal, screen_dx, screen_dy):
        """一侧相机基底下的流向（单位世界向量）与视口逃逸距离。

        方向由两视图中心的 2D 屏幕差投影到这一侧相机的 ``right/up`` 得到；逃逸距离
        按这一侧相机的投影参数估算，粒子才真正飞出 / 来自这个视口的边界。
        """
        from bandscope.extensions.volume_intro import (
            screen_vector_to_camera_world_direction,
            viewport_escape_distance,
        )

        fallback = (2.5 * max(float(half_diagonal), 1e-6))
        camera = getattr(plotter, "camera", None)
        if camera is None:
            return (1.0, 0.0, 0.0), fallback
        try:
            position = tuple(float(value) for value in camera.position)
            focal_point = tuple(float(value) for value in camera.focal_point)
            view_up = tuple(float(value) for value in camera.up)
        except Exception:
            return (1.0, 0.0, 0.0), fallback
        direction = screen_vector_to_camera_world_direction(
            screen_dx, screen_dy,
            camera_position=position,
            focal_point=focal_point,
            view_up=view_up,
        )
        try:
            view_angle = float(camera.GetViewAngle())
        except Exception:
            try:
                view_angle = float(getattr(camera, "view_angle", 30.0))
            except Exception:
                view_angle = 30.0
        try:
            parallel_projection = bool(camera.GetParallelProjection())
        except Exception:
            parallel_projection = False
        try:
            parallel_scale = float(camera.GetParallelScale())
        except Exception:
            parallel_scale = 1.0
        distance = viewport_escape_distance(
            center,
            half_diagonal,
            camera_position=position,
            focal_point=focal_point,
            view_angle=view_angle,
            aspect=cls._plotter_aspect(plotter),
            parallel_projection=parallel_projection,
            parallel_scale=parallel_scale,
        )
        return direction, float(distance)

    @staticmethod
    def _volume_flow_center(shape, origin, spacing):
        """体数据在场景里的中心与半对角线（粒子散开 / 逃逸距离的基准）。"""
        counts = np.asarray(shape, dtype=np.float64)
        spacing_values = np.asarray(spacing, dtype=np.float64)
        origin_values = np.asarray(origin, dtype=np.float64).reshape(-1)
        if origin_values.size != 3:
            origin_values = np.zeros(3, dtype=np.float64)
        extent = np.maximum(counts - 1.0, 0.0) * spacing_values
        return (
            tuple(float(value) for value in origin_values + 0.5 * extent),
            float(0.5 * np.linalg.norm(extent)),
        )

    def _migration_screen_direction(self, grid, view_out, view_in):
        """V1→V2 的 2D 屏幕单位方向（Qt 坐标：x 向右、y 向下）。

        两个视图的画面区矩形都来自 ``ViewGrid``；任一矩形缺失或中心重合时回退
        ``(1, 0)``（向右），保证宿主与插件拿到的永远是有限单位向量。
        """
        def rect(view_id):
            getter = getattr(grid, "view_body_rect", None) if grid is not None else None
            if callable(getter):
                try:
                    value = getter(view_id)
                    if value is not None:
                        return value
                except Exception:
                    pass
            getter = getattr(grid, "body_rect", None) if grid is not None else None
            if callable(getter):
                try:
                    value = getter(view_id)
                    if value is not None and not value.isEmpty():
                        return value
                except Exception:
                    pass
            return None

        first = rect(view_out)
        second = rect(view_in)
        dx = dy = 0.0
        try:
            if first is not None and second is not None:
                dx = float(second.center().x() - first.center().x())
                dy = float(second.center().y() - first.center().y())
        except Exception:
            dx = dy = 0.0
        length = float(np.hypot(dx, dy))
        if not np.isfinite(length) or length < 1e-9:
            return 1.0, 0.0
        return dx / length, dy / length

    def _maybe_start_volume_migration(self, render_context, spec) -> bool:
        """平铺多视图下裁剪 / 裁空开新 3D 视图：两端成对播一次定向迁移。

        只抽样一次：保留掩码（``retained_samples_mask``）在 V1 数据上按亮度抽一批
        物理体素，同一批体素分别换算到 V1 / V2 的世界网格与显示权重。前置条件任一
        不满足都不消费单视图载荷，调用方随后照旧走单视图退场 / 直接出图。
        """
        payload = self.__dict__.pop("_pending_volume_migration", None)
        if not payload:
            return False
        if spec is None or str(getattr(spec, "page_id", "")) != str(payload.get("page_id", "")):
            return False
        if not isinstance(render_context, dict) or render_context.get("view") != "3d":
            # 裁剪退化成二维页：这一页的过渡载荷（含显示数组快照）立即作废。
            self._drop_pending_transition_for(spec)
            return False
        if self._view_is_zoomed():
            return False
        session = self._plugin_session()
        if session is None:
            return False
        try:
            parameters = session.migration_parameters()
        except Exception:
            parameters = None
        if not parameters:
            return False
        count, _duration = parameters
        surfaces_in = self.__dict__.get("_active_surfaces")
        view_in = getattr(surfaces_in, "view_id", None)
        view_out = payload.get("source_view_id")
        if not view_in or not view_out or str(view_out) == str(view_in):
            return False
        surfaces_out = (self.__dict__.get("_view_surfaces") or {}).get(view_out)
        if surfaces_out is None or surfaces_out is surfaces_in:
            return False
        grid = self._view_zoom_grid()
        getter = getattr(grid, "visible_view_ids", None) if grid is not None else None
        if callable(getter):
            try:
                visible = set(str(item) for item in getter())
            except Exception:
                visible = None
            if visible is not None and (
                str(view_out) not in visible or str(view_in) not in visible
            ):
                return False
        volume_out = getattr(surfaces_out, "volume_session", None)
        volume_in = getattr(surfaces_in, "volume_session", None)
        if not getattr(volume_out, "active", False) or not getattr(volume_in, "active", False):
            return False
        context_out = payload.get("context") or payload.get("other")
        if not isinstance(context_out, dict):
            return False
        previous_spec = getattr(surfaces_out, "last_3d_spec", None)
        other_page = str((payload.get("other") or {}).get("page_id", "") or "")
        if (
            previous_spec is not None
            and other_page
            and str(getattr(previous_spec, "page_id", "")) != other_page
        ):
            return False
        try:
            data_out = np.asarray(context_out["data"])
            data_in = np.asarray(render_context["data"])
        except Exception:
            return False
        if data_out.ndim != 3 or data_in.ndim != 3 or data_out.size == 0 or data_in.size == 0:
            return False
        try:
            from bandscope.extensions.plugin_host import INTRO_REVEAL_MAX_VOXELS
        except Exception:
            INTRO_REVEAL_MAX_VOXELS = 48_000_000
        if data_out.size > INTRO_REVEAL_MAX_VOXELS or data_in.size > INTRO_REVEAL_MAX_VOXELS:
            return False
        level_out = getattr(volume_out, "level_info", None)
        level_in = getattr(volume_in, "level_info", None)
        if not level_out or not level_in:
            return False
        try:
            from bandscope.core.crop_model import retained_samples_mask

            mask = retained_samples_mask(context_out, render_context)
        except Exception:
            return False
        if mask is None or tuple(mask.shape) != tuple(data_out.shape):
            return False
        if not bool(mask.any()):
            # 空迁移：待播退场载荷连同显示数组快照一起丢弃，不播放任何动画。
            self._drop_pending_transition_for(spec)
            return False
        try:
            from bandscope.extensions.volume_intro import (
                display_positions,
                intro_world_positions,
                sample_intro_targets,
            )

            flat, weights_out = sample_intro_targets(
                data_out, level_out, count=count, seed=4000000007, restrict=mask
            )
        except Exception:
            return False
        if flat.size == 0:
            return False
        weights_out = np.asarray(weights_out, dtype=np.float32).reshape(-1)
        try:
            origin_out, spacing_out = volume_out.world_frame()
            origin_in, spacing_in = volume_in.world_frame()
        except Exception:
            return False
        bounds_out = (payload.get("other") or {}).get("data_bounds")
        bounds_in = render_context.get("data_bounds")
        try:
            start_out = tuple(int(bounds_out[2 * axis]) for axis in range(3)) if bounds_out else (0, 0, 0)
            start_in = tuple(int(bounds_in[2 * axis]) for axis in range(3)) if bounds_in else (0, 0, 0)
        except Exception:
            start_out = start_in = (0, 0, 0)
        ny, nz = data_out.shape[1], data_out.shape[2]
        ix = flat // (ny * nz)
        iy = (flat // nz) % ny
        iz = flat % nz
        fx = ix + start_out[0] - start_in[0]
        fy = iy + start_out[1] - start_in[1]
        fz = iz + start_out[2] - start_in[2]
        inside = (
            (fx >= 0) & (fx < data_in.shape[0])
            & (fy >= 0) & (fy < data_in.shape[1])
            & (fz >= 0) & (fz < data_in.shape[2])
        )
        if not bool(inside.all()):
            keep = np.flatnonzero(inside)
            if keep.size == 0:
                return False
            flat = flat[keep]
            weights_out = weights_out[keep]
            fx, fy, fz = fx[keep], fy[keep], fz[keep]
        values_in = data_in[fx, fy, fz]
        finite = np.isfinite(values_in)
        if not bool(finite.all()):
            keep = np.flatnonzero(finite)
            if keep.size == 0:
                return False
            flat = flat[keep]
            weights_out = weights_out[keep]
            fx, fy, fz = fx[keep], fy[keep], fz[keep]
            values_in = values_in[keep]
        try:
            weights_in = np.asarray(display_positions(values_in, level_in), dtype=np.float32)
        except Exception:
            return False
        flat_in = (fx * data_in.shape[1] + fy) * data_in.shape[2] + fz
        try:
            targets_out = intro_world_positions(
                flat, data_out.shape, origin=origin_out, spacing=spacing_out
            )
            targets_in = intro_world_positions(
                flat_in, data_in.shape, origin=origin_in, spacing=spacing_in
            )
        except Exception:
            return False
        screen_dx, screen_dy = self._migration_screen_direction(grid, view_out, view_in)
        center_out, half_out = self._volume_flow_center(data_out.shape, origin_out, spacing_out)
        center_in, half_in = self._volume_flow_center(data_in.shape, origin_in, spacing_in)
        try:
            direction_out, distance_out = self._camera_flow_geometry(
                getattr(surfaces_out, "plotter", None), center_out, half_out, screen_dx, screen_dy
            )
            direction_in, distance_in = self._camera_flow_geometry(
                getattr(surfaces_in, "plotter", None), center_in, half_in, screen_dx, screen_dy
            )
        except Exception:
            return False
        geometry = {
            "surfaces_out": surfaces_out,
            "surfaces_in": surfaces_in,
            "spec_out": previous_spec if previous_spec is not None else payload.get("spec_out"),
            "spec_in": spec,
            "context_out": context_out,
            "context_in": render_context,
            "shape_out": tuple(int(size) for size in data_out.shape),
            "shape_in": tuple(int(size) for size in data_in.shape),
            "full_shape_out": (payload.get("other") or {}).get("full_shape"),
            "full_shape_in": render_context.get("full_shape"),
            "data_bounds_out": bounds_out,
            "data_bounds_in": bounds_in,
            "retained_mask": mask,
            "flat_out": flat,
            "flat_in": flat_in,
            "weights_out": weights_out,
            "weights_in": weights_in,
            "targets_out": targets_out,
            "targets_in": targets_in,
            "direction_out": direction_out,
            "distance_out": distance_out,
            "direction_in": direction_in,
            "distance_in": distance_in,
            "cmap_out": payload.get("cmap"),
            "cmap_in": active_page_cmap(self),
        }
        try:
            started = bool(session.begin_volume_migration(geometry))
        except Exception as exc:
            print(f"Volume migration unavailable: {exc}")
            started = False
        if started:
            # 迁移接管了这次变化：同页的单视图退场载荷（含 outgoing 快照）不再播放。
            transition = self.__dict__.get("_pending_volume_transition")
            if isinstance(transition, dict) and str(
                transition.get("page_id", "")
            ) == str(getattr(spec, "page_id", "")):
                self.__dict__["_pending_volume_transition"] = None
        return started

    def _maybe_start_volume_transition(self, render_context, spec) -> None:
        """新页三维渲染完成后播放一次体数据过渡（插件能力）；失败不影响渲染。"""
        payload = self.__dict__.pop("_pending_volume_transition", None)
        if not payload:
            return
        if spec is None or str(getattr(spec, "page_id", "")) != str(payload.get("page_id", "")):
            return
        if not isinstance(render_context, dict) or render_context.get("view") != "3d":
            return
        session = self._plugin_session()
        if session is None:
            return
        outgoing = payload.get("outgoing")
        try:
            if outgoing is None:
                session.begin_volume_transition(str(payload.get("kind", "")), payload.get("other"))
            else:
                session.begin_volume_transition(
                    str(payload.get("kind", "")), payload.get("other"), outgoing=outgoing
                )
        except Exception as exc:
            print(f"Volume transition unavailable: {exc}")
        finally:
            payload["outgoing"] = None

    def _sync_controls_from_page(self, spec):
        self._restore_page_ui_state(spec)
        self._restore_enhancement_style()
        path_controller = self._path_slices()
        if path_controller is not None:
            path_controller.sync_display_controls(spec)

    def on_toggle_e_flip(self, checked):
        if self.base_raw_data is None:
            return

        # Axis controls describe a slab, while the crop draft can be an
        # arbitrary box. Reorient its labels without replacing its geometry.
        draft_bounds = self._crop_logical_bounds()
        self._refresh_core_display_state()
        self.update_ax_slider_range()
        if draft_bounds is None:
            self.sync_ax_sliders_to_box()
        self._persist_axis_interval_for_current_page()
        self._sync_slice_edits_from_logical_bounds(
            draft_bounds if draft_bounds is not None else self.precise_logical_bounds or self.clip_ranges
        )
        self.global_refresh()

    def on_rotation_angle_changed(self, angle=None):
        if self._syncing_controls:
            return
        if not self._rotation_allowed():
            self._reject_rotation()
            return
        if angle is None:
            angle = self.timeline_bar.get_rotation_angle()
        self.rotation_angle = round(float(angle), 2)
        self.timeline_bar.set_rotation_angle(self.rotation_angle)
        self._clear_axis_prefix_cache()

        if self.core.raw_data is not None:
            self.request_refresh(
                RefreshCause.ROTATION,
                RenderQuality.EXACT,
                immediate=True,
                snapshot={"rotation_angle": self.rotation_angle},
            )

    def _reject_rotation(self):
        """比例不等时旋转会变形：回到 0 度，不改动数据与选区。"""

        self.rotation_angle = 0.0
        for setter in (
            getattr(getattr(self, "timeline_bar", None), "set_rotation_angle", None),
            getattr(getattr(self, "canvas_tool_overlay", None), "set_rotation_angle", None),
        ):
            if setter is None:
                continue
            try:
                setter(0.0)
            except Exception:
                continue

    def on_rotation_angle_preview(self, angle=None):
        if self._syncing_controls:
            return
        if not self._rotation_allowed():
            self._reject_rotation()
            return
        try:
            if angle is None:
                angle = self.timeline_bar.get_rotation_angle()
            angle = float(angle)
        except (TypeError, ValueError):
            return
        self.rotation_angle = round(angle, 2)
        self._clear_axis_prefix_cache()
        if self.core.raw_data is not None:
            # 旋转预览会给体积 actor 设朝向，粒子不跟着变换：先结束正在播的过渡。
            session = self._plugin_session()
            if session is not None:
                session.cancel_volume_transition()
                session.cancel_volume_migration()
            # Actor rotation is cheap enough to follow each wheel step and does
            # not need to wait for the throttled numerical-preview timer.
            self._apply_rotation_actor_preview(self.rotation_angle)
            self.request_refresh(
                RefreshCause.ROTATION,
                interactive=True,
                snapshot={"rotation_angle": self.rotation_angle},
            )

    def _apply_rotation_actor_preview(self, angle):
        session = getattr(self, "volume_session", None)
        if session is None or not session.active or self.left_display_stack.currentWidget() is not self.plotter:
            return False
        target_angle = float(angle)
        if getattr(self, "_actor_preview_rotation_angle", None) == target_angle:
            return True
        try:
            delta = target_angle - float(self._rendered_rotation_angle)
            session.volume.SetOrigin(100.0, 100.0, 100.0)
            session.volume.SetOrientation(0.0, 0.0, delta)
            import inspect

            setter = session._set_interactive_quality
            if len(inspect.signature(setter).parameters) >= 2:
                setter(RenderQuality.PREVIEW.value, self.render_quality)
            else:
                setter(RenderQuality.PREVIEW.value)
            self.plotter.render()
            session.render_count += 1
            self._actor_preview_rotation_angle = target_angle
            return True
        except Exception:
            return False

    def _reset_volume_actor_transform(self):
        self._actor_preview_rotation_angle = None
        session = getattr(self, "volume_session", None)
        if session is None or not session.active:
            return
        try:
            session.volume.SetOrientation(0.0, 0.0, 0.0)
            session.volume.SetOrigin(100.0, 100.0, 100.0)
            session.volume.SetScale(1.0, 1.0, 1.0)
        except Exception:
            pass

    def _on_denoise_edited(self):
        if getattr(self, "_syncing_controls", False):
            return
        self._pending_denoise_methods = None
        self._pending_denoise_signature = None
        self._pending_denoise_scope_id = None
        self.page_render.set_denoise_execution_state("pending")

    def on_apply_denoise(self):
        if self.original_raw_data is None:
            self.page_render.set_denoise_execution_state("idle")
            return

        if not self.__dict__.get("data_scopes"):
            self._initialize_data_scopes()

        pending_roi_scope_id = self.__dict__.get("_pending_roi_scope_id")
        if pending_roi_scope_id:
            self._discard_roi_scope(
                pending_roi_scope_id,
                cancel_task=True,
                clear_cache=False,
                clear_pending=True,
            )

        methods = self._normalize_denoise_methods(
            self.page_render.get_denoise_settings()
        )
        signature = self._denoise_signature(methods)
        if signature != self.__dict__.get("_pending_denoise_signature"):
            self._pending_denoise_methods = None
            self._pending_denoise_signature = None
            self._pending_denoise_scope_id = None

        current_spec = self.left_workspace.current_spec()
        if current_spec is not None and current_spec.page_kind != "control_panel":
            target_spec = current_spec
        else:
            target_page_id = self.last_visual_page_id or self.left_workspace.home_page_id
            target_spec = self.left_workspace.page_by_id(target_page_id)
        if target_spec is None:
            self.page_render.set_denoise_execution_state("idle")
            return

        try:
            self._validate_denoise_for_scopes(methods)
        except ValueError as exc:
            self._pending_denoise_methods = None
            self._pending_denoise_signature = None
            self._pending_denoise_scope_id = None
            self._render_exact_ready = True
            self._update_export_button_states()
            self.page_render.set_denoise_execution_state("error", str(exc))
            return

        self._persist_page_ui_state(self.active_page_spec)
        if current_spec is None or current_spec.page_id != target_spec.page_id:
            self.left_workspace.activate_page(target_spec.page_id)

        if signature == self.__dict__.get("_pending_denoise_signature"):
            self.page_render.set_denoise_execution_state("running")
            return

        # Every committed configuration creates a new global generation.  This
        # invalidates older work without attempting an unsafe hard cancel.
        target_descriptor = self._scope_for_spec(target_spec)
        target_scope_id = (
            target_descriptor.scope_id if target_descriptor is not None else self.FULL_SCOPE_ID
        )
        request = self.refresh_coordinator.make_request(
            self._global_denoise_page_id(),
            RefreshCause.DENOISE,
            RenderQuality.EXACT,
            {
                "denoise_signature": signature,
                "source_id": id(self.original_raw_data),
                "scope_id": target_scope_id,
            },
        )

        if not methods:
            self._commit_shared_denoise((), None, signature, target_scope_id)
            self.page_render.set_denoise_execution_state("applied")
            self.request_refresh(
                RefreshCause.DENOISE,
                RenderQuality.EXACT,
                immediate=True,
            )
            return

        cached_scope_result = None
        if hasattr(self, "_scope_data_cache"):
            cached_scope_result = self._scope_data_cache.get(
                self._scope_cache_key(target_scope_id, signature)
            )
        if signature == self.shared_denoise_signature and (
            cached_scope_result is not None
            or (
                target_scope_id == self.FULL_SCOPE_ID
                and self.shared_denoised_raw_data is not None
            )
        ):
            self._pending_denoise_methods = None
            self._pending_denoise_signature = None
            self._pending_denoise_scope_id = None
            self.page_render.set_denoise_execution_state("applied")
            self.request_refresh(
                RefreshCause.DENOISE,
                RenderQuality.EXACT,
                immediate=True,
            )
            return

        self._pending_denoise_methods = self._copy_state(methods)
        self._pending_denoise_signature = signature
        self._pending_denoise_scope_id = target_scope_id
        self._render_exact_ready = False
        self.page_render.set_denoise_execution_state("running")
        self._update_export_button_states()
        job = self._build_denoise_job(target_descriptor, methods)

        def work():
            result = self.backend_manager.execute(job)
            result.metadata["denoise_methods"] = self._copy_state(methods)
            result.metadata["scope_id"] = target_scope_id
            return result

        self.refresh_coordinator.submit_compute(request, work)

    def on_load(self):
        path, _ = QFileDialog.getOpenFileName(
            self,
            "选择数据文件",
            "",
            "Supported Files (*.npz *.mat *.bsview.json);;BandScope View (*.bsview.json);;NumPy Files (*.npz);;MATLAB Files (*.mat)",
        )
        if not path:
            return
        self.load_data(path)

    @staticmethod
    def _canonical_data_aliases(data):
        canonical = np.asarray(data, dtype=np.float32)
        canonical.setflags(write=False)
        return canonical, canonical, canonical

    def _prepare_load_target(self, path):
        if path.lower().endswith(".mat"):
            default_name = os.path.splitext(os.path.basename(path))[0] + ".npz"
            target_path, _ = QFileDialog.getSaveFileName(self, "保存转换后的 npz", default_name, "NumPy Files (*.npz)")
            if not target_path:
                return None

            try:
                convert_mat_to_npz(path, target_path)
            except Exception as exc:
                self._show_message("MAT 转换失败", f"无法将 .mat 文件转换为 .npz：\n{exc}", QMessageBox.Critical)
                return None
            return target_path
        return path

    def _reset_loaded_data_state(self, target_path):
        """兼容入口：把当前窗口状态切到"刚加载一份数据"的初始值。"""
        self._prime_loaded_data_state(target_path)

    def _restore_initial_controls_after_load(self):
        self._syncing_controls = True
        try:
            self.timeline_bar.restore_state(self.initial_control_state.get("image"), block_signals=True)
            self.page_render.restore_state(self.initial_control_state.get("render"), block_signals=True)
            self.page_control_blank.restore_state(self.initial_control_state.get("denoise_detail"), block_signals=True)
            self._select_control_page(int(self.initial_control_state.get("active_control_tab", 0)))
        finally:
            self._syncing_controls = False

    def _configure_loaded_time_controls(self, info):
        if not self._has_time_axis():
            self.time_space = None
            self.time_interval = None
            self.timeline_bar.time_space = None
            self.timeline_bar.time_interval = None
            return
        self.time_space = self._time_space_for_data()
        initial = float(self.time_space.coords[0])
        self.time_interval = self.time_space.as_interval(
            low=initial, up=initial, locked=True
        )
        self.timeline_bar.sync_time_interval(self.time_space, self.time_interval, True)
        self.time_interval_controller.bind(self.time_space, self.time_interval)
        self.timeline_bar.set_total_frames(info[3])

    def _reset_workspace_after_load(self):
        # 只收起当前裁剪交互，不清空其它数据源尚未应用的选区草稿。
        for name in ("crop_controller", "selection_controller"):
            controller = self.__dict__.get(name)
            if controller is not None:
                controller.deactivate()
        self.canvas_tool_overlay.close_selection_panel()
        self._set_canvas_box_mode("none")
        self.update_ax_slider_range()
        self._sync_slice_edits_from_logical_bounds()
        self._configure_time_controls()
        # 轴标题是会话内设置，换数据后整体作废（页面标题也回到各自的自动名字）。
        self._axis_titles().clear()
        self._reset_axis_title_interaction()
        home_spec = self.left_workspace.home_spec()
        if home_spec is not None:
            home_spec.data_scope_id = self.FULL_SCOPE_ID
            home_spec.params.clear()
            home_spec.params["data_scope_label"] = "完整数据"
            if self.time_interval is not None:
                home_spec.params["time_interval"] = self.time_interval.as_dict()
            home_spec.params["control_state"] = self._capture_control_state()
            self._persist_home_page_state(home_spec)
            self._refresh_scope_hint(home_spec)
        self._restore_home_page_title()
        # 新数据默认完整轴范围、未锁定：旧区间不能带到新数据上。
        self.axis_interval = None
        self.axis_space = None
        self.left_workspace.reset_to_home()
        self._bind_axis_interval(self.left_workspace.home_spec(), animate=False)
        self._bind_time_interval(self.left_workspace.home_spec(), animate=False)
        self.plotter.set_background(theme.CANVAS_BG)
        self.global_refresh()
        # 新数据使用固定默认等轴视角，世界 +Z 始终对应 E 索引增大方向。
        # 此刻场景里还没有体积，真正的取景推迟到第一次 3D 渲染之后。
        self._pending_default_camera = True

    def load_data(self, path):
        """加载入口：每次成功都新增独立数据源，不覆盖已打开的分析。"""
        if str(path).lower().endswith(".bsview.json"):
            try:
                return self._load_recipe_by_format(path)
            except Exception as exc:
                self._show_message("复现文件加载失败", str(exc), QMessageBox.Critical)
                return False
        target_path = self._prepare_load_target(path)
        if not target_path:
            return False
        return self.open_npz_source(path, target_path)

    # ------------------------------------------------------------------
    # 积分区间：物理空间 + 唯一真值
    # ------------------------------------------------------------------
    def _coords_for_axis(self, axis_index):
        key = AnalyzerCore.AXIS_INDEX_MAP.get(int(axis_index), "X")
        coords = (getattr(self.core, "coords", None) or {}).get(key)
        if coords is None:
            return np.array([], dtype=np.float64)
        # 区间控件按原始坐标工作：E 翻转只是显示镜像，不改变坐标顺序。
        return np.asarray(coords, dtype=np.float64).flatten()

    def _axis_space_for_index(self, axis_index, spec=None):
        """按轴向构造物理空间描述；切片页使用来源实际保留的有效范围。"""
        key = AnalyzerCore.AXIS_INDEX_MAP.get(int(axis_index), "X")
        space = AxisSpace(
            key,
            self._coords_for_axis(axis_index),
            unit=(getattr(self.core, "coord_units", None) or {}).get(key),
            source=(getattr(self.core, "coord_sources", None) or {}).get(key, "index"),
        )
        params = spec.params if spec is not None else {}
        domain = params.get("axis_domain") or {}
        minimum = domain.get("minimum")
        maximum = domain.get("maximum")
        if minimum is not None and maximum is not None:
            space.minimum = max(space.minimum, float(minimum))
            space.maximum = min(space.maximum, float(maximum))
            if space.maximum < space.minimum:
                space.minimum = space.maximum = float(minimum)
        return space

    def _axis_interval_context(self, spec=None):
        """当前页面需要哪种区间编辑：``(轴向下标, 编辑模式, 是否显示位置控件)``。"""
        spec = spec if spec is not None else self.__dict__.get("active_page_spec")
        if spec is None or self.core.raw_data is None:
            return 0, IntervalEditMode.DISABLED, False

        params = spec.params or {}
        kind = spec.page_kind
        if kind in {"axis_integral", "axis_integral_crop"}:
            return int(params.get("axis_index", 0)), IntervalEditMode.FULL, True
        if kind == "second_derivative" and params.get("source_view") == "2d":
            if params.get("source_page_kind") == "axis_integral":
                return int(params.get("axis_index", 0)), IntervalEditMode.FULL, True
            if params.get("source_page_kind") == "home":
                return int(params.get("slice_axis", 0)), IntervalEditMode.FULL, True
            return 0, IntervalEditMode.DISABLED, False
        if kind == "home":
            slice_axis = self._spec_slice_axis(spec)
            if slice_axis is not None:
                return int(slice_axis), IntervalEditMode.FULL, True
        return 0, IntervalEditMode.DISABLED, False

    def _spec_slice_axis(self, spec):
        """页面是否呈现 3D 数据体里的一张切片；是则返回该切片的轴向下标。"""
        params = spec.params or {}
        info = params.get("home_slice_info")
        if isinstance(info, dict) and "axis" in info:
            return int(info["axis"])

        regions = params.get("crop_regions") or []
        first = regions[0] if regions else None
        if not isinstance(first, dict) or first.get("view") != "3d":
            return None
        axes = list(first.get("axes") or [])
        bounds = list(first.get("bounds") or [])
        if len(axes) != 3 or len(bounds) != 6:
            return None
        flat = [index for index in range(3) if bounds[2 * index] == bounds[2 * index + 1]]
        # 三维范围里恰好塌缩一根轴才是单层切片；多根塌缩属于非法裁剪。
        return flat[0] if len(flat) == 1 else None

    def _slice_physical_position(self, spec, axis_index):
        """切片页当前的物理位置；取不到时返回 None。"""
        params = spec.params or {}
        info = params.get("home_slice_info")
        if isinstance(info, dict) and int(info.get("axis", -1)) == int(axis_index):
            coords = self._coords_for_axis(axis_index)
            return float(coords[int(np.clip(info.get("index", 0), 0, len(coords) - 1))]) if coords.size else None

        regions = params.get("crop_regions") or []
        first = regions[0] if regions else None
        if isinstance(first, dict) and first.get("view") == "3d":
            bounds = list(first.get("bounds") or [])
            if len(bounds) == 6 and bounds[2 * axis_index] == bounds[2 * axis_index + 1]:
                # 裁剪区域保存的是原始物理坐标，换算回采样下标也要走原始坐标。
                index = self.core.physical_to_logical(axis_index, bounds[2 * axis_index])
                return float(self.core.logical_to_physical(axis_index, index))
        state = params.get("axis_interval")
        if isinstance(state, dict):
            low = state.get("low")
            if low is not None:
                return float(low)
        return None

    def _restore_axis_interval(self, spec, space, mode):
        """恢复页面自己的区间；旧页面从已保存的整数索引范围迁移。"""
        params = (spec.params if spec is not None else None) or {}
        state = params.get("axis_interval")
        interval = None
        if isinstance(state, dict) and state.get("axis_key") == space.key:
            # 区间保存的是原始物理坐标；E 翻转只镜像画面，不影响保存值。
            interval = AxisInterval.from_dict(state)

        if interval is None and spec is not None:
            axis_index = self._spec_slice_axis(spec)
            if axis_index is None and spec.page_kind == "second_derivative":
                axis_index = int(params.get("slice_axis", -1))
            position = None if axis_index is None else self._slice_physical_position(spec, axis_index)
            if position is None and spec.page_kind == "second_derivative" and "slice_index" in params:
                coords = self._coords_for_axis(int(params.get("slice_axis", 0)))
                if coords.size:
                    position = float(coords[int(np.clip(params["slice_index"], 0, coords.size - 1))])
            if position is not None:
                position = min(max(float(position), space.minimum), space.maximum)
                interval = space.as_interval(low=position, up=position, locked=True)

        if interval is None:
            legacy_low = params.get("low")
            legacy_up = params.get("up", legacy_low)
            if legacy_low is not None:
                interval = AxisInterval.from_indices(
                    space.coords,
                    int(legacy_low),
                    int(legacy_up if legacy_up is not None else legacy_low),
                    axis_key=space.key,
                )

        if interval is None:
            interval = space.as_interval()
        else:
            interval.set_bounds(space.minimum, space.maximum)
        return interval

    def _bind_axis_interval(self, spec, *, animate=True):
        """页面切换时把区间模型和控件绑到该页自己的轴与状态上。"""
        # 换页即换区间对象：先收起左上角定位器，避免在下一次渲染同步之前
        # 还按上一页的轴与区间响应拖动。缩略图的收起状态按页保留：同一页重新
        # 聚焦（切视图回来）不动，换页才恢复展开。
        self._bind_slice_locator_page(spec)
        self._hide_slice_locator()
        axis_index, mode, show_position = self._axis_interval_context(spec)
        controller = self.__dict__.get("axis_interval_controller")
        bar = self.__dict__.get("timeline_bar")

        if mode == IntervalEditMode.DISABLED:
            self.axis_space = None
            self.axis_interval = None
            if controller is not None:
                controller.clear()
            if bar is not None:
                bar.set_position_visible(False, animate=animate)
            return

        space = self._axis_space_for_index(axis_index, spec)
        interval = self._restore_axis_interval(spec, space, mode)
        self.axis_space = space
        self.axis_interval = interval
        if spec is not None and spec.page_kind == "home" and self._spec_slice_axis(spec) is not None:
            low, up, mid = self._axis_logical_values_for(axis_index)
            self.home_slice_info = {
                "axis": int(axis_index), "index": int(mid), "mode": "integral", "range": (low, up),
            }
            spec.params["home_slice_info"] = dict(self.home_slice_info)
        if controller is not None:
            controller.set_mode(mode)
            controller.bind(space, interval)
        if bar is not None:
            bar.set_position_visible(show_position, animate=animate)

    def update_ax_slider_range(self, *, reset=False):
        """坐标方向或有效范围变化后重建物理空间，并夹回已有区间。"""
        if self.core.raw_data is None:
            return
        axis_index, mode, _show = self._axis_interval_context(self.__dict__.get("active_page_spec"))
        if mode == IntervalEditMode.DISABLED:
            return
        space = self._axis_space_for_index(axis_index, self.__dict__.get("active_page_spec"))
        interval = self.__dict__.get("axis_interval")
        previous_space = self.__dict__.get("axis_space")
        remapped = False
        if (
            not reset and interval is not None and previous_space is not None
            and space.key == previous_space.key == "E"
            and not np.array_equal(space.coords, previous_space.coords)
            and np.array_equal(space.coords, previous_space.coords[::-1])
        ):
            # 坐标方向真的反转（例如重新载入反向坐标）：保留同一采样选区与
            # 亚采样端点，物理上下限重新排序，不能把旧上限直接当作新上限。
            # E 翻转开关不再改变坐标顺序，不会走这里。
            interval = interval.reverse_coordinates(previous_space.coords)
            remapped = True
        if reset or interval is None or (mode == IntervalEditMode.POSITION and not remapped):
            interval = self._restore_axis_interval(
                self.__dict__.get("active_page_spec"), space, mode
            ) if not reset else space.as_interval()
        else:
            interval.set_bounds(space.minimum, space.maximum)
        self.axis_space = space
        self.axis_interval = interval

        controller = self.__dict__.get("axis_interval_controller")
        if controller is not None:
            controller.bind(space, interval)

    def _axis_input_logical_values(self):
        """区间映射到采样下标（低、高、中心），供计算与页面参数使用。"""
        spec = self.left_workspace.current_spec()
        axis_index = self._axis_index_for_interval(spec) if spec is not None else 0
        return self._axis_logical_values_for(axis_index)

    def _axis_logical_values_for(self, axis_index):
        coords = self._coords_for_axis(axis_index)
        interval = self.axis_interval
        if interval is None:
            maximum = max(len(coords) - 1, 0)
            return 0, maximum, maximum // 2
        low_idx, up_idx = interval.to_indices(coords)
        mid_idx = int(np.clip(nearest_index(coords, interval.center), low_idx, up_idx))
        return low_idx, up_idx, mid_idx

    def on_axis_lock_changed(self, _locked):
        """锁定只改变保存状态，不触发重算。"""
        if self._syncing_controls:
            return
        self._persist_axis_interval_state()

    def _persist_axis_interval_state(self, spec=None):
        """把当前区间写回页面参数，并派生出整数范围供计算读取。"""
        interval = self.axis_interval
        target_spec = spec or self.left_workspace.current_spec()
        if interval is None or target_spec is None or target_spec.page_kind == "control_panel":
            return

        axis_index = self._axis_index_for_interval(target_spec)
        coords = self._coords_for_axis(axis_index)
        low_idx, up_idx = interval.to_indices(coords)
        mid_idx = int(np.clip(nearest_index(coords, interval.center), low_idx, up_idx))

        params = target_spec.params
        params["axis_interval"] = interval.as_dict()

        if target_spec.page_kind == "second_derivative" and params.get("source_view") == "2d":
            source_kind = params.get("source_page_kind")
            if source_kind == "home":
                params["slice_index"] = int(mid_idx)
                params["integral_low"] = int(low_idx)
                params["integral_up"] = int(up_idx)
                return
            if source_kind == "axis_integral":
                params["integral_low"] = int(low_idx)
                params["integral_up"] = int(up_idx)
                params["integral_mid"] = int(mid_idx)
                return

        if target_spec.page_kind == "home":
            # 主页（含单层切片）不读 low/up/mid：切片位置由
            # _update_slice_source_range 写回 home_slice_info 与裁剪链。
            return

        params["low"] = int(low_idx)
        params["up"] = int(up_idx)
        params["mid"] = int(mid_idx)

    def _axis_index_for_interval(self, spec):
        if spec.page_kind == "second_derivative" and spec.params.get("source_view") == "2d":
            if spec.params.get("source_page_kind") == "home":
                return int(spec.params.get("slice_axis", 0))
        if spec.page_kind == "home":
            slice_axis = self._spec_slice_axis(spec)
            if slice_axis is not None:
                return int(slice_axis)
        return int(spec.params.get("axis_index", 0))

    def _toast_success(self, title, text):
        """成功提示：窗口装配完成前（或测试中无管理器时）静默跳过。"""
        manager = self.__dict__.get("toast_manager")
        if manager is not None:
            manager.show(text, level="success", title=title)

    # ------------------------------------------------------------------
    # 图片导出（截图样式）
    # ------------------------------------------------------------------

    def _update_screenshot_tooltip(self):
        """按钮提示中显示当前视图族的样式名，例如“截图样式：3D · 极简”。"""
        btn = getattr(self, "btn_tb_shot", None)
        if btn is None:
            return
        style_name = ""
        try:
            from bandscope.exporting.publication_export import committed_style_for

            spec = self.left_workspace.current_spec() if hasattr(self, "left_workspace") else None
            family = None
            if spec is not None and spec.page_kind != "control_panel" and self.core.raw_data is not None:
                context = getattr(self, "current_render_context", None)
                if isinstance(context, dict):
                    from bandscope.exporting.publication_models import view_family_for

                    family = view_family_for(context.get("view"))
            if family is None:
                family = "3d"
            style, _ = committed_style_for(self.settings, family)
            style_name = f"：{style.full_name}"
        except Exception:
            style_name = ""
        btn.setToolTip(f"截图样式{style_name} (Ctrl+S)：选择样式并预览导出")

    def open_publication_dialog(self):
        """打开唯一的截图样式面板（按当前视图冻结快照）。"""
        # PyQt5 中未捕获的槽函数异常会 qFatal 终止进程：此处兜底一切异常。
        try:
            dialog = self.__dict__.get("_publication_dialog")
            if dialog is None:
                from bandscope.exporting.publication_dialog import PublicationExportDialog

                dialog = PublicationExportDialog(self)
                self._publication_dialog = dialog
            if dialog.isVisible():
                dialog.raise_()
                dialog.activateWindow()
                return
            dialog.open_for_current_view()
        except Exception as exc:  # noqa: BLE001 - 槽函数绝不允许异常逃逸
            self._show_message(
                "无法打开截图样式面板", f"{type(exc).__name__}: {exc}", QMessageBox.Warning
            )

    def open_blender_project_dialog(self, blend_path=None):
        """打开独立 Blender 工程对话框；无数据时也可回读已有工程。"""
        try:
            dialog = self.__dict__.get("_blender_project_dialog")
            if dialog is None:
                from bandscope.exporting.blender_project_dialog import BlenderProjectDialog

                dialog = BlenderProjectDialog(self)
                self._blender_project_dialog = dialog
            if blend_path:
                return dialog.open_existing(blend_path)
            dialog.show_export()
            return True
        except Exception as exc:  # noqa: BLE001 - Qt 槽不允许异常逃逸
            self._show_message(
                "无法打开 Blender 工程对话框", f"{type(exc).__name__}: {exc}", QMessageBox.Warning
            )
            return False

    def _seed_second_derivative_axis_control_state(self, spec):
        if (
            spec is None
            or spec.page_kind != "second_derivative"
            or spec.params.get("source_view") != "2d"
            or self.core.raw_data is None
        ):
            return

        params = spec.params
        if params.get("source_page_kind") == "home":
            axis_index = int(params.get("slice_axis", -1))
            if axis_index not in (0, 1):
                return
            low = up = mid = int(params["slice_index"])
        elif params.get("source_page_kind") == "axis_integral":
            axis_index = int(params.get("axis_index", -1))
            if axis_index not in (0, 1):
                return
            low, up = sorted(
                (int(params["integral_low"]), int(params["integral_up"]))
            )
            mid = int(params.get("integral_mid", round((low + up) / 2)))
            mid = int(np.clip(mid, low, up))
        else:
            return

        self._seed_axis_interval_params(spec, axis_index=axis_index, low=low, up=up, mid=mid)

        control_state = spec.params.get("control_state") or self._capture_control_state()
        self._store_control_state(spec, control_state)

    def _build_axis_integral_spec(self):
        params = self._build_axis_request_params()
        title = f"{params['axis_name']}积分_{self._integral_length(params['low'], params['up'])}"

        source_spec = self._current_home_source_spec()
        source_page_id = (
            source_spec.page_id
            if source_spec is not None
            else self.left_workspace.home_page_id
        )

        spec = AnalysisPageSpec(
            page_id=self._make_page_id(),
            title=title,
            page_kind="axis_integral",
            source_module="data_process",
            params=params,
            source_page_id=source_page_id,
        )
        self._seed_control_state_for_spec(spec)
        return spec

    def _build_slice_dos_spec(self, *, use_selections=False):
        current = self.left_workspace.current_spec()
        if current is None or current.page_kind == "control_panel":
            current = self._current_visual_spec()
        if current is not None and current.page_kind in {"home", "axis_integral", "axis_integral_crop"}:
            integral_page = current.page_kind in {"axis_integral", "axis_integral_crop"}
            resolved = self._resolved_axis_integral_params(current) if integral_page else None
            base = self._compute_base_render_context(current)
            if base is not None:
                regions = copy.deepcopy(current.params.get("crop_regions", []))
                if (
                    integral_page
                    and base.get("view") == "2d"
                    and "selection_controller" in self.__dict__
                ):
                    controller = self.__dict__.get("selection_controller")
                    selection = None
                    if controller is not None and controller.commit_edits():
                        active_id = getattr(controller, "active_selection_id", None)
                        selection = dict(controller.selections_for_page()).get(active_id)
                    plot_axes = base.get("plot_axes") or {}
                    expected_axes = (plot_axes.get("x_key"), plot_axes.get("y_key"))
                    if (
                        selection is None
                        or selection.view != "2d"
                        or tuple(selection.axes) != expected_axes
                    ):
                        self._show_message(
                            "无法积分",
                            "请在当前二维切片页建立并激活有效框选范围。",
                            QMessageBox.Warning,
                        )
                        return None
                    selection_angle = float(base.get(
                        "rotation_angle", self.rotation_angle
                    ) or 0.0)
                    if abs(selection_angle) >= 1e-6:
                        selection = capture_selection_geometry(
                            base, selection, rotation_angle=selection_angle
                        )
                    region = copy.deepcopy(selection.to_dict())
                    region["operation"] = "crop"
                    regions.append(region)
                if current.page_kind == "home":
                    context = self._compute_render_context(current)
                else:
                    context = apply_crop_regions(
                        base, regions,
                        rotation_angle=float(base.get("rotation_angle", self.rotation_angle) or 0.0),
                    )
                volume_boxes = bool(
                    use_selections and current.page_kind == "home"
                    and context is not None and context.get("view") == "3d"
                )
                boxes = self._live_selection_regions(current, context) if volume_boxes else []
                if volume_boxes:
                    # 先在当前页上验证几何，避免建页后才在逐帧计算里报错。
                    selections_union_mask(context, boxes)
                if context.get("view") == "2d" or regions or volume_boxes:
                    if context.get("crop_empty"):
                        self._show_message("无法积分", "当前裁剪范围内没有有效数据。", QMessageBox.Warning)
                        return None
                    # Only geometry is frozen; data is recomputed for every delay.
                    # A 3D template covers a crop chain that collapses to a slice.
                    template = {key: copy.deepcopy(base[key]) for key in (
                        "view", "slice_info", "plot_axes", "plot_logical_bounds",
                        "data_bounds", "full_shape",
                    ) if key in base}
                    if resolved is not None:
                        template["slice_info"] = dict(
                            template.get("slice_info") or {},
                            mode="integral",
                            range=(int(resolved["low"]), int(resolved["up"])),
                        )
                    if base["view"] == "2d" and "plot_logical_bounds" not in template:
                        axes = [key for i, key in enumerate(("X", "Y", "E"))
                                if i != int(base["slice_info"]["axis"])]
                        template["plot_logical_bounds"] = {
                            "x_low": 0, "x_up": len(base["coords"][axes[0]]) - 1,
                            "y_low": 0, "y_up": len(base["coords"][axes[1]]) - 1,
                        }
                    slice_source = {
                        "context": template,
                        "crop_regions": regions,
                        "source_page": self._freeze_derived_source(
                            current, regions=regions
                        ),
                    }
                    if volume_boxes:
                        slice_source["selection_regions"] = boxes
                    spec = AnalysisPageSpec(
                        page_id=self._make_page_id(),
                        title=f"切片内强度积分 - {current.title}",
                        page_kind="slice_dos", source_module="data_process",
                        source_page_id=current.page_id,
                        data_scope_id=current.data_scope_id,
                        params={"slice_source": slice_source},
                    )
                    self._seed_control_state_for_spec(spec)
                    return spec

        clip_info = self._get_clip_slices(self.clip_ranges)
        if clip_info is None:
            self._show_message("未进行切片设置", "请使用顶部“裁剪”按钮设置范围并裁剪。", QMessageBox.Warning)
            return None

        _, index_bounds = clip_info
        x1, x2, y1, y2, z1, z2 = index_bounds
        source_spec = self._current_home_source_spec()
        spec = AnalysisPageSpec(
            page_id=self._make_page_id(),
            title=f"切片内强度积分 [{x1}:{x2}, {y1}:{y2}, {z1}:{z2}]",
            page_kind="slice_dos",
            source_module="data_process",
            params={
                "clip_ranges": list(self.clip_ranges),
                "source_rotation_angle": float(self.rotation_angle),
            },
            source_page_id=source_spec.page_id if source_spec is not None else self.left_workspace.home_page_id,
            data_scope_id=getattr(source_spec or current, "data_scope_id", "full"),
        )
        self._seed_control_state_for_spec(spec)
        return spec

    def _live_selection_regions(self, spec, context):
        """把页面上全部框选盒框冻结成并集积分的纳入范围。"""
        controller = self.__dict__.get("selection_controller")
        if controller is None or context is None:
            return []
        controller.commit_edits()
        angle = float(context.get(
            "rotation_angle", self._rotation_angle_for_spec(spec)
        ) or 0.0)
        regions = []
        for _selection_id, selection in controller.selections_for_page(spec.page_id):
            if selection is None or selection.view != "3d":
                continue
            # 盒框在积分里一律按纳入范围处理，与当前裁剪/裁空模式无关。
            inclusion = CropSelection(
                selection.view, selection.axes, selection.bounds, selection.e_flip,
                "crop", selection.rotation_angle, selection.logical_bounds,
            )
            regions.append(capture_selection_geometry(
                context, inclusion, rotation_angle=angle
            ).to_dict())
        return regions

    def _create_slice_dos_result_from_selections(self):
        current = self.left_workspace.current_spec()
        if current is None or current.page_kind == "control_panel":
            current = self._current_visual_spec()
        if not self._integration_has_time_axis(current):
            self._show_message(
                "静态数据",
                "当前数据不包含扫描轴，无法计算切片内强度积分。",
                QMessageBox.Information,
            )
            return None
        if not self._integration_action_available("builtin:slice_dos", current):
            self._show_message(
                "无法积分",
                "请在三维体、有效切片或轴积分页面使用切片内强度积分。",
                QMessageBox.Warning,
            )
            return None
        try:
            spec = self._build_slice_dos_spec(use_selections=True)
        except ValueError as exc:
            self._show_message("无法积分", str(exc), QMessageBox.Warning)
            return None
        if spec is None:
            return None
        spec.title = self._make_unique_page_title(spec.title)
        self._publish_result_page(spec)
        self._update_export_button_states()
        return spec.page_id

    def _build_energy_dos_spec(self):
        current_spec = self.left_workspace.current_spec()
        if current_spec is None or current_spec.page_kind == "control_panel":
            current_spec = self._current_visual_spec()
        if current_spec is None:
            return None

        t_low, t_up = self._time_indices_for_spec(current_spec)
        delay_text = self._current_delay_text(t_low)
        if t_up > t_low:
            delay_text = f"{delay_text}~{self._current_delay_text(t_up)}"
        spec_params = {
            "source_page_kind": "home",
            **self._time_interval_params_for_spec(current_spec),
        }
        title = f"Energy-DOS [T={t_low}/{delay_text}]"

        if current_spec.page_kind in {"axis_integral", "axis_integral_crop"}:
            params = self._resolved_axis_integral_params(current_spec)
            if params is None or int(params["axis_index"]) not in (0, 1):
                self._show_message(
                    "Cannot create Energy DOS",
                    "Energy DOS from axis-integral pages is only available when the 2D plot contains E.",
                    QMessageBox.Warning,
                )
                return None

            spec_params = {
                "source_page_id": current_spec.page_id,
                "source_page_kind": "axis_integral",
                "axis_index": int(params["axis_index"]),
                "integral_low": int(params["low"]),
                "integral_up": int(params["up"]),
                "integral_mid": int(params["mid"]),
                **self._time_interval_params_for_spec(current_spec),
            }
            crop_rect = self._axis_crop_rect_from_params(current_spec.params)
            if crop_rect is not None:
                spec_params.update(
                    {
                        "crop_k_low": int(crop_rect["x_low"]),
                        "crop_k_up": int(crop_rect["x_up"]),
                        "crop_e_low": int(crop_rect["y_low"]),
                        "crop_e_up": int(crop_rect["y_up"]),
                    }
                )
            title = f"Energy-DOS [{self._second_derivative_plot_label(spec_params)}{self._crop_rect_title_suffix(spec_params)}]"
        elif current_spec.page_kind == "home":
            if self._integration_home_slice_axis(current_spec) == 2:
                self._show_message(
                    "无法生成 Energy DOS", "当前 XY 切面不包含能量轴。", QMessageBox.Warning
                )
                return None
            if (
                self.clip_ranges is not None
                and not current_spec.params.get("crop_regions")
                and (self._scope_for_spec(current_spec) or DataScopeDescriptor.full(self.original_raw_data.shape)).is_full
            ):
                spec_params["clip_ranges"] = list(self.clip_ranges)
                title = f"Energy-DOS [Clipped T={t_low}/{delay_text}]"

        spec_params["energy_source"] = self._freeze_derived_source(current_spec)
        spec_params["source_rotation_angle"] = spec_params["energy_source"]["rotation_angle"]
        spec = AnalysisPageSpec(
            page_id=self._make_page_id(),
            title=title,
            page_kind="energy_dos",
            source_module="data_process",
            source_page_id=current_spec.page_id,
            data_scope_id=current_spec.data_scope_id,
            params=spec_params,
        )
        self._seed_control_state_for_spec(spec)
        return spec

    def _show_edc_curve_source_error(self):
        self._show_message(
            "Cannot create EDC curve",
            "Please first crop a rectangular region from a Z-axis integral result page, then create the single EDC curve.",
            QMessageBox.Warning,
        )

    def _build_edc_curve_spec(self):
        current_spec = self.left_workspace.current_spec()
        if current_spec is None or current_spec.page_kind != "axis_integral_crop":
            self._show_edc_curve_source_error()
            return None

        params = self._resolved_axis_integral_params(current_spec)
        if params is None or int(params["axis_index"]) != 2:
            self._show_edc_curve_source_error()
            return None

        crop_rect = self._axis_crop_rect_from_params(current_spec.params)
        if crop_rect is None:
            self._show_edc_curve_source_error()
            return None

        spec_params = {
            "source_page_id": current_spec.page_id,
            "source_page_kind": "axis_integral_crop",
            "axis_index": 2,
            "integral_low": int(params["low"]),
            "integral_up": int(params["up"]),
            "integral_mid": int(params["mid"]),
            **self._time_interval_params_for_spec(current_spec),
            "crop_k_low": int(crop_rect["x_low"]),
            "crop_k_up": int(crop_rect["x_up"]),
            "crop_e_low": int(crop_rect["y_low"]),
            "crop_e_up": int(crop_rect["y_up"]),
        }

        spec = AnalysisPageSpec(
            page_id=self._make_page_id(),
            title=self._edc_curve_title(spec_params),
            page_kind="edc_curve",
            source_module="data_process",
            source_page_id=current_spec.page_id,
            params=spec_params,
        )
        raw_data, coords = self._get_display_state_for_spec(current_spec)
        if self._build_edc_curve_context_from_params(raw_data, coords, spec.params) is None:
            self._show_edc_curve_source_error()
            return None
        self._seed_control_state_for_spec(spec)
        return spec

    def _crop_regions_for_derivative(self, current_spec):
        """Recover slice geometry and the 2D crop tail of a cropped home page.

        A cropped home page is a persistent result: either a collapsed 2D
        single layer (first region flattens one 3D axis) or a cropped
        transient slice.  The derivative must reproduce exactly what the page
        displays, so rebuild or reuse only the target page's exact render context
        and keep the remaining 2D crop chain for the derivative page.
        """
        regions = current_spec.params.get("crop_regions") or []
        if not regions:
            return None, []
        context = self._context_for_publication_capture(current_spec)
        if context is None or context.get("crop_empty") or context.get("view") != "2d":
            return None, []
        slice_info = context.get("slice_info") or {}
        if "axis" not in slice_info or "index" not in slice_info:
            return None, []
        recovered = {"axis": int(slice_info["axis"]), "index": int(slice_info["index"])}
        if regions[0].get("view") == "3d":
            trailing = copy.deepcopy(list(regions[1:]))
        else:
            trailing = copy.deepcopy(list(regions))
        return recovered, trailing

    def _build_second_derivative_spec(self, *, derivative_axis=None):
        current_spec = self.left_workspace.current_spec()
        if current_spec is None:
            return None

        if current_spec.page_kind == "home":
            crop_slice_info, crop_tail = self._crop_regions_for_derivative(current_spec)
            slice_info = current_spec.params.get("home_slice_info", self.home_slice_info) or crop_slice_info
            if slice_info is None:
                if derivative_axis is None:
                    derivative_axis = self._ask_second_derivative_axis()
                if derivative_axis is None:
                    return None
                spec_params = {
                    "source_page_id": current_spec.page_id,
                    "source_page_kind": "home",
                    "source_view": "3d",
                    "derivative_axis": derivative_axis,
                    **self._time_interval_params_for_spec(current_spec),
                    "clip_ranges": self._copy_state(self.clip_ranges),
                }
            else:
                slice_axis = int(slice_info.get("axis", -1))
                if slice_axis not in (0, 1):
                    self._show_message("无法生成二阶导", "当前切面不包含能量轴，暂不支持沿能量轴做二阶导。", QMessageBox.Warning)
                    return None
                spec_params = {
                    "source_page_id": current_spec.page_id,
                    "source_page_kind": "home",
                    "source_view": "2d",
                    "slice_axis": slice_axis,
                    "slice_index": int(slice_info["index"]),
                    "derivative_axis": 2,
                    **self._time_interval_params_for_spec(current_spec),
                }
                if crop_tail:
                    spec_params["crop_regions"] = crop_tail

            if spec_params["source_view"] == "3d" and current_spec.params.get("crop_regions"):
                spec_params["crop_regions"] = copy.deepcopy(
                    list(current_spec.params["crop_regions"])
                )
            source_label = self._second_derivative_source_label(spec_params)
            spec = AnalysisPageSpec(
                page_id=self._make_page_id(),
                title=f"二阶导 [{source_label}]",
                page_kind="second_derivative",
                source_module="data_process",
                source_page_id=current_spec.page_id,
                params=spec_params,
            )
        elif current_spec.page_kind in {"axis_integral", "axis_integral_crop"}:
            params = self._resolved_axis_integral_params(current_spec)
            if params is None:
                return None
            axis_index = int(params["axis_index"])

            if axis_index not in (0, 1):
                self._show_message("无法生成二阶导", "当前切面不包含能量轴，暂不支持沿能量轴做二阶导。", QMessageBox.Warning)
                return None

            source_label = self._second_derivative_source_label(
                {"source_page_kind": "axis_integral", "axis_index": axis_index}
            )
            spec = AnalysisPageSpec(
                page_id=self._make_page_id(),
                title=f"二阶导 [{source_label}]",
                page_kind="second_derivative",
                source_module="data_process",
                source_page_id=current_spec.page_id,
                params={
                    "source_page_id": current_spec.page_id,
                    "source_page_kind": "axis_integral",
                    "source_view": "2d",
                    "derivative_axis": 2,
                    "axis_index": int(axis_index),
                    "integral_low": int(params["low"]),
                    "integral_up": int(params["up"]),
                    "integral_mid": int(params["mid"]),
                    **self._time_interval_params_for_spec(current_spec),
                },
            )
            for key in ("source_3d", "axis_domain"):
                if current_spec.params.get(key) is not None:
                    spec.params[key] = copy.deepcopy(current_spec.params[key])
            crop_rect = self._axis_crop_rect_from_params(current_spec.params)
            if crop_rect is not None:
                spec.params.update(
                    {
                        "crop_k_low": int(crop_rect["x_low"]),
                        "crop_k_up": int(crop_rect["x_up"]),
                        "crop_e_low": int(crop_rect["y_low"]),
                        "crop_e_up": int(crop_rect["y_up"]),
                    }
                )
        else:
            self._show_message(
                "无法生成二阶导",
                "仅支持主页 3D/2D 或 X/Y 轴积分页面。",
                QMessageBox.Warning,
            )
            return None

        spec.data_scope_id = current_spec.data_scope_id
        spec.params["derivative_source"] = self._freeze_derived_source(current_spec)
        spec.params["source_rotation_angle"] = spec.params["derivative_source"]["rotation_angle"]
        sd_params = self.page_control_blank.get_second_derivative_params()
        spec.params["second_derivative_params"] = sd_params

        raw_data, coords = self._get_display_state_for_spec(current_spec)
        if spec.params.get("source_view") == "3d":
            derivative_axis = int(spec.params.get("derivative_axis", -1))
            coordinate_key = {0: "X", 1: "Y", 2: "E"}.get(derivative_axis)
            context = (
                {"view": "3d"}
                if raw_data is not None
                and coords is not None
                and coordinate_key is not None
                and coords.get(coordinate_key) is not None
                else None
            )
        else:
            context = self._build_second_derivative_context_from_params(raw_data, coords, spec.params)
        if context is None:
            self._show_message("无法生成二阶导", "当前页面或所选方向不符合二阶导计算条件。", QMessageBox.Warning)
            return None

        self._seed_control_state_for_spec(spec)
        self._seed_second_derivative_axis_control_state(spec)
        return spec

    def sync_ax_sliders_to_box(self):
        if not self._can_show_interactive_box():
            return

        current = self.left_workspace.current_spec()
        axis_idx = self._axis_index_for_interval(current) if current is not None else 0
        low, up, _ = self._axis_input_logical_values()
        # Each integration-axis selection describes a slab through the whole
        # current data volume.  Start from full bounds so restrictions from a
        # previously selected axis never accumulate.
        bounds = list(self._get_full_logical_bounds())

        if axis_idx == 0:
            bounds[0], bounds[1] = low, up
        elif axis_idx == 1:
            bounds[2], bounds[3] = low, up
        else:
            bounds[4], bounds[5] = low, up

        current_bounds = list(self.precise_logical_bounds) if self.precise_logical_bounds is not None else None
        if current_bounds == bounds:
            return

        self._rebuild_interactive_box(bounds)
        self._sync_slice_edits_from_logical_bounds(bounds)

    def _analysis_sliders_control_active_2d_page(self, spec):
        """位置控件能直接影响当前显示结果的页面：积分页、裁剪结果、切片页、2D 二阶导。"""
        if spec is None:
            return False
        if spec.page_kind in {"axis_integral", "axis_integral_crop"}:
            return True
        if spec.page_kind == "second_derivative" and spec.params.get("source_view") == "2d":
            return True
        return spec.page_kind == "home" and self._spec_slice_axis(spec) is not None

    def schedule_axis_refresh(self):
        """拖动中的区间变化：保存页面状态并请求一次预览刷新。"""
        if self.core.raw_data is None or self._syncing_controls:
            return

        # On the home 3D view these controls are only a convenient way to move
        # the interactive selection box.  Do not enqueue a render request:
        # its delayed EXACT pass would rebuild the box from stale clip bounds.
        if self._can_show_interactive_box():
            self.sync_ax_sliders_to_box()

        self._persist_axis_interval_for_current_page()

        current_spec = self.left_workspace.current_spec()
        if not self._analysis_sliders_control_active_2d_page(current_spec):
            return
        self.request_refresh(
            RefreshCause.ANALYSIS,
            interactive=True,
            preview_interval_ms=8,
        )

    def flush_axis_refresh(self):
        """一次操作落定（释放滑条 / 输入提交）：精确刷新一次。"""
        if self.core.raw_data is None:
            return
        self.auto_refresh_integral(exact=True)

    def on_axis_bound_released(self):
        if self.core.raw_data is None:
            return
        self.auto_refresh_integral(exact=True)

    def _freeze_axis_source_page(self, source):
        params = copy.deepcopy(source.params)
        for key in list(params):
            if key.startswith("_restored_"):
                params.pop(key, None)
        if source.page_kind == "home":
            params.update(self._time_interval_params_for_spec(source))
            params["clip_ranges"] = copy.deepcopy(self.clip_ranges)
            params["home_slice_info"] = copy.deepcopy(self.home_slice_info)
        return {
            "page_kind": source.page_kind,
            "params": params,
            "data_scope_id": source.data_scope_id,
            "rotation_angle": self._rotation_angle_for_spec(source),
            "cache_page_id": str(source.page_id),
        }

    def _freeze_derived_source(self, source, *, regions=None):
        snapshot = self._freeze_axis_source_page(source)
        params = snapshot["params"]
        if source.page_kind in {"axis_integral", "axis_integral_crop"}:
            resolved = self._resolved_axis_integral_params(source)
            if resolved is not None:
                params.update(copy.deepcopy(resolved))
        if regions is not None:
            params["crop_regions"] = copy.deepcopy(list(regions))
        params["source_rotation_angle"] = float(snapshot["rotation_angle"])
        return snapshot

    def _build_canvas_axis_slice_spec(self, source, axis_index):
        snapshot = self._freeze_axis_source_page(source)
        context = self._compute_frozen_axis_source(snapshot)
        if context is None:
            return None
        axis_index = int(axis_index)
        key = AnalyzerCore.AXIS_INDEX_MAP[axis_index]
        coords = self._coords_for_axis(axis_index)
        bounds = context.get("data_bounds") or [
            value for size in context["data"].shape[:3] for value in (0, size - 1)
        ]
        low_bound, up_bound = sorted(int(value) for value in bounds[2 * axis_index:2 * axis_index + 2])
        effective = coords[low_bound:up_bound + 1]
        if not effective.size:
            return None
        minimum = float(np.min(effective))
        maximum = float(np.max(effective))
        single = effective.size == 1 or minimum == maximum
        low = minimum if single else minimum + (maximum - minimum) * 0.25
        up = minimum if single else minimum + (maximum - minimum) * 0.75
        interval = AxisInterval(
            minimum, maximum, low=low, up=up, locked=single, axis_key=key,
        )
        low_index, up_index = interval.to_indices(coords)
        mid_index = int(np.clip(nearest_index(coords, interval.center), low_index, up_index))
        params = {
            "axis_index": axis_index,
            "axis_name": ["X轴", "Y轴", "Z轴"][axis_index],
            "axis_domain": {"minimum": minimum, "maximum": maximum},
            "axis_interval": interval.as_dict(),
            "low": int(low_index),
            "up": int(up_index),
            "mid": int(mid_index),
            "source_page_kind": source.page_kind,
            "source_3d": snapshot,
            "3d_source_page_id": source.page_id,
            **self._time_interval_params_for_spec(source),
        }
        plane = {0: "YZ", 1: "XZ", 2: "XY"}[axis_index]
        spec = AnalysisPageSpec(
            page_id=self._make_page_id(),
            title=self._make_unique_page_title(f"{plane} 切片"),
            page_kind="axis_integral",
            source_module="canvas_axis_slice",
            source_page_id=source.page_id,
            source_title=source.title,
            data_scope_id=source.data_scope_id,
            params=params,
        )
        self._seed_control_state_for_spec(spec)
        return spec

    def on_canvas_axis_slice(self, plane):
        source = self.left_workspace.current_spec()
        axis_index = {"xy": 2, "xz": 1, "yz": 0}.get(str(plane))
        if source is None or axis_index is None or not self._camera_view_active():
            return
        self._persist_active_page_state()
        spec = self._build_canvas_axis_slice_spec(source, axis_index)
        if spec is None:
            self._show_message("无法生成切片", "当前三维来源没有可用数据。", QMessageBox.Information)
            return
        self._publish_result_page(spec)

    def on_return_to_3d_source(self):
        current = self.left_workspace.current_spec()
        source_id = current.params.get("3d_source_page_id") if current is not None else None
        source_id = source_id or (current.source_page_id if current is not None else None)
        if source_id and self.left_workspace.page_by_id(source_id) is not None:
            self.left_workspace.activate_page(source_id)

    def on_apply_axis_integral(self):
        current = self.left_workspace.current_spec()
        axis_index = self._axis_index_for_interval(current) if current is not None else 0
        candidate_spec = self._build_canvas_axis_slice_spec(current, axis_index) if self._camera_view_active() else None
        if candidate_spec is not None:
            self._publish_result_page(candidate_spec)

    def _persist_axis_interval_for_current_page(self):
        """把当前区间写回它所属的页面（含单层切片的源范围）。"""
        current_spec = self.left_workspace.current_spec()
        if current_spec is None or self.__dict__.get("axis_interval") is None:
            return
        self._persist_axis_interval_state(current_spec)
        if self._spec_slice_axis(current_spec) is not None:
            self._update_slice_source_range(current_spec)

    def auto_refresh_integral(self, exact=False):
        if self._crop_enabled():
            self.sync_ax_sliders_to_box()

        # 先保存：3D 主页上输入框提交的区间同样要写回页面参数，否则切页
        # 回来会退回完整范围，而输入框和选择盒还停在用户输入的值上。
        self._persist_axis_interval_for_current_page()

        current_spec = self.left_workspace.current_spec()
        if not self._analysis_sliders_control_active_2d_page(current_spec):
            return
        self.request_refresh(
            RefreshCause.ANALYSIS,
            RenderQuality.EXACT if exact else RenderQuality.PREVIEW,
            immediate=True,
        )

    def _integration_core_for_spec(self, spec):
        core = self.__dict__.get("core")
        manager = self.__dict__.get("source_manager")
        if manager is None or spec is None:
            return core
        owner = manager.owner_of(spec.page_id)
        if owner is None or manager.is_active(owner):
            return core
        session = manager.get(owner)
        return (session.state or {}).get("core", core) if session is not None else None

    def _integration_has_time_axis(self, spec):
        core = self._integration_core_for_spec(spec)
        raw_data = getattr(core, "raw_data", None)
        return (
            bool(getattr(core, "has_time_axis", False))
            and raw_data is not None
            and getattr(raw_data, "ndim", 0) >= 4
            and int(raw_data.shape[3]) > 1
        )

    @staticmethod
    def _integration_axis_index(spec):
        try:
            axis_index = int(spec.params.get("axis_index", 0))
        except (TypeError, ValueError, AttributeError):
            return None
        return axis_index if axis_index in (0, 1, 2) else None

    @staticmethod
    def _integration_home_slice_axis(spec):
        params = getattr(spec, "params", {}) or {}
        info = params.get("home_slice_info")
        if isinstance(info, dict) and info:
            try:
                axis_index = int(info["axis"])
            except (KeyError, TypeError, ValueError):
                return -1
            return axis_index if axis_index in (0, 1, 2) else -1

        for region in params.get("crop_regions") or ():
            if not isinstance(region, dict):
                return -1
            view = region.get("view")
            if view == "3d":
                bounds = region.get("bounds") or ()
                if len(bounds) != 6:
                    return -1
                try:
                    collapsed = [
                        index for index in range(3)
                        if float(bounds[2 * index]) == float(bounds[2 * index + 1])
                    ]
                except (TypeError, ValueError):
                    return -1
                if len(collapsed) == 1:
                    return collapsed[0]
                continue
            if view == "2d":
                axes = set(region.get("axes") or ())
                remaining = [
                    index for index, key in enumerate(("X", "Y", "E")) if key not in axes
                ]
                return remaining[0] if len(remaining) == 1 else -1
            return -1
        return None

    def _integration_action_available(self, action_key, spec):
        if spec is None:
            return False
        kind = getattr(spec, "page_kind", None)
        integral_kind = kind in {"axis_integral", "axis_integral_crop"}
        axis_index = self._integration_axis_index(spec) if integral_kind else None

        if action_key == "builtin:slice_dos":
            if not self._integration_has_time_axis(spec):
                return False
            if integral_kind:
                return axis_index is not None
            # 3D 主页上的交互盒框本身就是积分范围：只要来源带扫描轴就可用，
            # 具体范围在建页时按当前页的全部盒框冻结。
            return kind == "home"
        if action_key == "builtin:energy_dos":
            return kind == "home" or (integral_kind and axis_index in (0, 1))
        if action_key == "builtin:second_derivative":
            if integral_kind:
                return axis_index in (0, 1)
            if kind != "home":
                return False
            return self._integration_home_slice_axis(spec) in (None, 0, 1)
        return False

    def _integration_actions_for_parent(self, parent_page_id):
        workspace = self.left_workspace
        spec = workspace.page_by_id(parent_page_id)
        core = self._integration_core_for_spec(spec)
        if spec is None or getattr(core, "raw_data", None) is None:
            return []

        actions = [
            (key, label, float(order))
            for key, label, order in self.BUILTIN_PAGE_CREATE_ACTIONS
            if self._integration_action_available(key, spec)
        ]
        session = self._plugin_session()
        if session is not None:
            try:
                can_freeze = session.can_freeze_source(spec)
                plugin_actions = session.integration_actions() if can_freeze else ()
            except Exception as exc:
                print(f"Integration action discovery failed: {type(exc).__name__}: {exc}")
                plugin_actions = ()
            for item in plugin_actions or ():
                try:
                    key, label, order = item
                    key = str(key).strip()
                    label = str(label).strip()
                    order = float(order)
                except (TypeError, ValueError):
                    continue
                if key and label:
                    actions.append((key, label, order))
        actions.sort(key=lambda item: (item[2], item[1], item[0]))
        return actions

    def _append_analysis_actions(self, menu):
        """把当前页的「处理分析」入口挂到视图右键菜单；没有合法动作时不出现。"""
        spec = self._current_spec()
        page_id = getattr(spec, "page_id", None)
        if page_id is None:
            return False
        try:
            actions = self._integration_actions_for_parent(page_id)
        except Exception as exc:
            print(f"Analysis action discovery failed: {type(exc).__name__}: {exc}")
            return False
        if not actions:
            return False
        submenu = menu.addMenu("处理分析")
        for key, label, _order in actions:
            action = submenu.addAction(label)
            action.setData(key)
            action.triggered.connect(
                lambda _checked=False, pid=page_id, action_key=key: self._on_page_create_requested(
                    pid, action_key
                )
            )
        return True

    def _on_page_create_requested(self, parent_page_id, action_key):
        workspace = self.left_workspace
        parent = workspace.page_by_id(parent_page_id)
        if parent is None:
            return None

        if getattr(parent, "group_id", None) is not None:
            self._on_group_page_activation_requested(parent_page_id)
        else:
            workspace.activate_page(parent_page_id)
        current = workspace.current_spec()
        if current is None or current.page_id != parent_page_id:
            return None

        key = str(action_key)
        allowed = {item[0] for item in self._integration_actions_for_parent(parent_page_id)}
        if key == "builtin:slice_dos" and self._integration_action_available(key, parent):
            allowed.add(key)
        current = workspace.current_spec()
        if key not in allowed or current is None or current.page_id != parent_page_id:
            return None

        if key == "builtin:slice_dos" and not self._integration_has_time_axis(current):
            self._show_message(
                "静态数据",
                "当前数据不包含扫描轴，无法计算切片内强度积分。",
                QMessageBox.Information,
            )
            return None
        builders = {
            "builtin:slice_dos": self._build_slice_dos_spec,
            "builtin:energy_dos": self._build_energy_dos_spec,
            "builtin:second_derivative": self._build_second_derivative_spec,
        }
        builder = builders.get(key)
        if builder is not None:
            spec = builder()
            if spec is None:
                return None
            spec.title = self._make_unique_page_title(spec.title)
            self._publish_result_page(spec)
            return spec.page_id

        plugin_id, separator, action_id = key.partition(":")
        session = self._plugin_session()
        if not separator or not plugin_id or not action_id or session is None:
            return None
        result = session.invoke_integration_action(plugin_id, action_id)
        self._update_export_button_states()
        return result


    def _clear_axis_crop_selector(self):
        selectors = getattr(self, "axis_crop_selectors", None)
        if selectors is None:
            selectors = {}
            self.axis_crop_selectors = selectors
        legacy = getattr(self, "axis_crop_selector", None)
        if legacy is not None and legacy not in selectors.values():
            selectors[self._active_box_key() or 0] = legacy
        for selector in selectors.values():
            try:
                selector.dispose()
            except Exception:
                pass
        selectors.clear()
        self.axis_crop_selector = None

    def _clear_axis_crop_overlay(self, redraw=False):
        if self.axis_crop_overlay is not None:
            try:
                self.axis_crop_overlay.remove()
            except Exception:
                pass
            self.axis_crop_overlay = None
        if redraw and self.left_display_stack.currentIndex() == 1:
            self.canvas_2d.draw_idle()

    def _clear_axis_crop_interaction(self, redraw=False):
        self._clear_axis_crop_selector()
        self._clear_axis_crop_overlay(redraw=redraw)

    def _axis_crop_selector_will_blit(self, event):
        if event is None or event.inaxes is not self.ax_2d:
            return False
        selectors = list((getattr(self, "axis_crop_selectors", None) or {}).values())
        legacy = getattr(self, "axis_crop_selector", None)
        if legacy is not None and legacy not in selectors:
            selectors.append(legacy)
        return any(
            selector.active and getattr(selector, "_eventpress", None) is not None
            for selector in selectors
        )

    def _active_2d_blit_artists(self):
        artists = self._enhancement_blit_artists()
        overlay = self.axis_crop_overlay
        if overlay is not None:
            artists.append(overlay)

        selectors = list((getattr(self, "axis_crop_selectors", None) or {}).values())
        legacy = getattr(self, "axis_crop_selector", None)
        if legacy is not None and legacy not in selectors:
            selectors.append(legacy)
        for selector in selectors:
            for artist in getattr(selector, "artists", ()):
                artists.append(artist)

        annotation = getattr(self.plot_coordinate_tooltip, "annotation", None)
        if annotation is not None:
            artists.append(annotation)
        path_controller = self.__dict__.get("path_slice_controller")
        if path_controller is not None:
            artists.extend(path_controller.blit_artists())
        return artists

    def _sync_active_2d_blit_background(self):
        background = getattr(self.ax_2d, "_arpes_preview_background", None)
        if background is None:
            return

        self.plot_coordinate_tooltip._background = background
        selectors = list((getattr(self, "axis_crop_selectors", None) or {}).values())
        legacy = getattr(self, "axis_crop_selector", None)
        if legacy is not None and legacy not in selectors:
            selectors.append(legacy)
        for selector in selectors:
            selector.background = background
        enhancement = getattr(self, "_enhancement_selector", None)
        if enhancement is not None:
            enhancement.background = background

    # ------------------------------------------------------------------
    # 轴标题
    # ------------------------------------------------------------------
    def _reset_axis_title_interaction(self):
        controller = getattr(self, "axis_title_controller", None)
        if controller is not None:
            controller.reset_interaction()

    def _reads_2d_canvas(self):
        stack = getattr(self, "left_display_stack", None)
        return stack is not None and stack.currentWidget() is getattr(self, "canvas_2d", None)

    def _axis_title_dragging(self):
        controller = getattr(self, "axis_title_controller", None)
        return bool(controller is not None and controller.dragging)

    @staticmethod
    def _axis_title_axis_keys(slice_info, plot_axes):
        """2D 图上实际的横纵轴键：以 plot_axes 为准，缺省按切面回退。"""
        x_key = (plot_axes or {}).get("x_key")
        y_key = (plot_axes or {}).get("y_key")
        if x_key and y_key:
            return str(x_key), str(y_key)
        axis_index = int((slice_info or {}).get("axis", 2))
        info = My3DAnalyzer._axis_plot_info(axis_index)
        return info["x_key"], info["y_key"]

    def _axis_label_text(self, axis_key):
        """坐标标签规则与导出共用一份：单位缺失不猜，索引回退标 index。

        只有时间类型的扫描轴在来源没声明单位时按 fs；其他扫描类型使用实际名称与单位。
        """
        core = self.__dict__.get("core")
        sources = dict(getattr(core, "coord_sources", {}) or {})
        units = dict(getattr(core, "coord_units", {}) or {})
        assignment = getattr(core, "axis_assignment", None)
        if str(axis_key) == "delay" and assignment is not None and assignment.has_scan:
            name = assignment.display_scan_name
            return axis_label(
                "delay",
                str(sources.get(axis_key, "index")),
                units.get(axis_key),
                name=None if assignment.is_time and name == "时间" else name,
                use_time_default=assignment.is_time,
            )
        return axis_label(
            str(axis_key),
            str(sources.get(axis_key, "index")),
            units.get(axis_key),
        )

    def _axis_title_defaults(self, x_key, y_key):
        return {"x": self._axis_label_text(x_key), "y": self._axis_label_text(y_key)}

    def _current_spec(self):
        """当前页 spec；只填了部分属性的测试桩同样适用。"""
        workspace = self.__dict__.get("left_workspace")
        getter = getattr(workspace, "current_spec", None)
        if getter is None:
            return None
        try:
            return getter()
        except Exception:
            return None

    def _axis_title_context(self, context=None, spec=None, page_id=None):
        """2D 页的轴标题上下文（key + 默认文字）；非 2D 视图返回 None。"""
        context = self.__dict__.get("current_render_context") if context is None else context
        if not isinstance(context, dict) or context.get("view") != "2d":
            return None
        if spec is None and page_id is None:
            spec = self._current_spec()
        page_id = spec.page_id if spec is not None else page_id
        if page_id is None:
            return None
        x_key, y_key = self._axis_title_axis_keys(
            context.get("slice_info"), context.get("plot_axes")
        )
        return {
            "key": axis_title_key(page_id, "2d", (x_key, y_key)),
            "defaults": self._axis_title_defaults(x_key, y_key),
        }

    def _axis_title_snapshot_texts(self, page_id, view, context):
        """导出快照使用的主画布自定义轴名；没改过的轴不出现在结果里。

        只是把主画布的文字如实交给导出：风格的轴标签覆盖仍然优先，
        拖动位置不参与导出排版。
        """
        state = self._axis_titles()
        titles = {}
        if view == "2d":
            title_context = self._axis_title_context(context, page_id=page_id)
            if title_context is None:
                return titles
            for axis in ("x", "y"):
                value = state.text(title_context["key"], axis)
                if value is not None:
                    titles[axis] = value
            return titles
        key = self._three_d_axis_title_key(page_id=page_id)
        if key is None:
            return titles
        for axis in self.THREE_D_AXIS_KEYS:
            value = state.text(key, axis)
            if value is not None:
                titles[axis] = value
        return titles

    def _axis_titles(self):
        """会话内的轴标题状态；测试桩没有该属性时给一个空状态。"""
        state = self.__dict__.get("axis_title_state")
        return state if state is not None else AxisTitleState()

    def _render_2d_axis_titles(self, context, spec):
        """2D 渲染参数：默认文字与用户覆盖合成后的标题与位置。"""
        title_context = self._axis_title_context(context, spec)
        if title_context is None:
            return None, None
        state = self._axis_titles()
        return state.resolve(title_context["key"], title_context["defaults"]), {
            axis: state.position(title_context["key"], axis)
            for axis in ("x", "y")
            if state.position(title_context["key"], axis) is not None
        }

    THREE_D_AXIS_KEYS = ("X", "Y", "E")

    def _three_d_axis_title_key(self, spec=None, page_id=None):
        if spec is None and page_id is None:
            spec = self._current_spec()
        page_id = spec.page_id if spec is not None else page_id
        if page_id is None:
            return None
        return axis_title_key(page_id, "3d", self.THREE_D_AXIS_KEYS)

    def _three_d_axis_titles(self, spec=None):
        defaults = dict(zip(self.THREE_D_AXIS_KEYS, VisualEngine.DEFAULT_3D_AXIS_TITLES))
        key = self._three_d_axis_title_key(spec)
        if key is None:
            return tuple(defaults[axis] for axis in self.THREE_D_AXIS_KEYS)
        resolved = self._axis_titles().resolve(key, defaults)
        return tuple(resolved[axis] for axis in self.THREE_D_AXIS_KEYS)

    def _ask_axis_title(self, axis, current_text, default_text):
        """2D 轴标题改名弹窗；取消返回 None。"""
        dialog = AxisTitleDialog(
            self,
            axis_label="横" if axis == "x" else "纵",
            text=current_text,
            default_text=default_text,
        )
        try:
            if dialog.exec_() != AxisTitleDialog.Accepted:
                return None
            if dialog.restored_default():
                return RESTORE_DEFAULT_TEXT
            return dialog.title_text()
        finally:
            dialog.deleteLater()

    def _edit_three_d_axis_titles(self):
        """3D 主画布右键入口：一次编辑 X / Y / E 三条轴名。"""
        key = self._three_d_axis_title_key()
        if key is None:
            return
        defaults = dict(zip(self.THREE_D_AXIS_KEYS, VisualEngine.DEFAULT_3D_AXIS_TITLES))
        state = self._axis_titles()
        current = state.resolve(key, defaults)
        dialog = ThreeAxisTitlesDialog(
            self,
            axis_names=self.THREE_D_AXIS_KEYS,
            texts=current,
            defaults=VisualEngine.DEFAULT_3D_AXIS_TITLES,
        )
        try:
            if dialog.exec_() != ThreeAxisTitlesDialog.Accepted:
                return
            if dialog.restored_default():
                changed = state.reset_texts(key)
            else:
                titles = dialog.title_texts()
                changed = False
                for axis in self.THREE_D_AXIS_KEYS:
                    changed = state.set_text(key, axis, titles.get(axis, "")) or changed
        finally:
            dialog.deleteLater()
        if changed:
            self._on_axis_title_changed()

    def _set_axis_title_cursor(self, cursor):
        if cursor is None:
            self._update_crop_cursor()
            return
        self.canvas_2d.setCursor(cursor)

    def _on_axis_title_changed(self):
        """标题或位置变了：清掉快速刷新缓存并整帧重绘。"""
        for attribute in ("_arpes_preview_background", "_arpes_preview_background_signature"):
            if hasattr(self.ax_2d, attribute):
                setattr(self.ax_2d, attribute, None)
        self.request_refresh(RefreshCause.OVERLAY, RenderQuality.EXACT, immediate=True)

    def _append_axis_title_actions(self, menu, owner, global_pos):
        """把轴标题入口挂到右键菜单上；当前视图没有轴标题时不动菜单。"""
        context = self.__dict__.get("current_render_context")
        view = context.get("view") if isinstance(context, dict) else None
        if view not in {"2d", "3d"}:
            return False

        state = self._axis_titles()
        if view == "2d":
            controller = getattr(self, "axis_title_controller", None)
            title_context = self._axis_title_context(context)
            if controller is None or title_context is None:
                return False
            menu.addSeparator()
            key = title_context["key"]
            for axis, name in (("x", "横轴标题…"), ("y", "纵轴标题…")):
                action = menu.addAction(name)
                action.triggered.connect(
                    lambda _checked=False, target=axis: controller.edit(target)
                )
            reset_text = menu.addAction("恢复默认文字")
            reset_text.setEnabled(bool(state.texts(key)))
            reset_text.triggered.connect(lambda: controller.reset_texts())
            reset_position = menu.addAction("恢复默认位置")
            reset_position.setEnabled(
                any(state.position(key, axis) is not None for axis in ("x", "y"))
            )
            reset_position.triggered.connect(lambda: controller.reset_positions())
        else:
            menu.addSeparator()
            key = self._three_d_axis_title_key()
            action = menu.addAction("轴标题…")
            action.triggered.connect(self._edit_three_d_axis_titles)
            reset_text = menu.addAction("恢复默认文字")
            reset_text.setEnabled(bool(key and state.texts(key)))
            reset_text.triggered.connect(self._restore_three_d_axis_titles)

        return True

    def _restore_three_d_axis_titles(self):
        key = self._three_d_axis_title_key()
        if key is None:
            return
        if self._axis_titles().reset_texts(key):
            self._on_axis_title_changed()

    def _show_axis_title_menu(self, owner, global_pos):
        """裁剪模式下的右键菜单：处理分析、轴标题与局部增强。"""
        menu = QMenu(owner)
        menu.setStyleSheet(self.CONTEXT_MENU_STYLE)
        try:
            has_analysis = self._append_analysis_actions(menu)
            has_titles = self._append_axis_title_actions(menu, owner, global_pos)
            has_enhancement = self._append_enhancement_actions(menu)
            if not has_analysis and not has_titles and not has_enhancement:
                return False
            menu.exec_(global_pos)
        finally:
            menu.deleteLater()
        return True

    def _context_for_display_refresh(self, spec, cause, previous):
        if getattr(spec, "page_kind", None) == self.PATH_SLICE_PAGE_KIND:
            return self._compute_render_context(spec)
        if (previous is not None and cause in {RefreshCause.DISPLAY_MAPPING, RefreshCause.TRANSFER_FUNCTION}
                and self.__dict__.get("_render_context_page_id") == getattr(spec, "page_id", None)):
            return previous
        return self._compute_render_context(spec)

    def _context_for_publication_capture(self, spec):
        context = self.__dict__.get("current_render_context")
        if (self.__dict__.get("_render_exact_ready") and context is not None
                and self.__dict__.get("_render_context_page_id") == spec.page_id):
            return context
        return self._compute_render_context(spec)

    def _render_active_page(self, quality=RenderQuality.EXACT, cause=None):
        spec = self.left_workspace.current_spec() or self.left_workspace.home_spec()
        if spec is None:
            self._hide_slice_locator()
            return

        previous_context = self.current_render_context
        preserve_2d_interaction = bool(
            quality == RenderQuality.PREVIEW
            and isinstance(self.current_render_context, dict)
            and self.current_render_context.get("view") == "2d"
            and self.left_display_stack.currentIndex() == 1
        )
        if not preserve_2d_interaction:
            self.plot_coordinate_tooltip.hide(redraw=False)
            self.current_render_context = None
            self._clear_axis_crop_interaction(redraw=False)
            self._reset_axis_title_interaction()

        if spec.page_kind == "control_panel":
            self._clear_enhancement_interaction()
            self._sync_enhancement_controls(spec)
            self._activate_crop_context(spec, None)
            self.left_display_stack.setCurrentIndex(2)
            self._clear_interactive_box()
            self.plotter.render()
            self._set_camera_view_visible(False)
            self._hide_slice_locator()
            return

        if self.core.raw_data is None:
            self._clear_enhancement_interaction()
            self._sync_enhancement_controls(spec)
            self._activate_crop_context(spec, None)
            self.left_display_stack.setCurrentIndex(0)
            self.volume_session.clear(render=False)
            self._clear_interactive_box()
            self.plotter.render()
            VisualEngine.clear_2d_colorbar(self.ax_2d)
            self.ax_2d.clear()
            self.canvas_2d.draw()
            # 未加载数据时也会停在索引 0 的 3D 容器上，但那里没有可调的场景。
            self._set_camera_view_visible(False)
            self._hide_slice_locator()
            return

        try:
            context = self._context_for_display_refresh(spec, cause, previous_context)
        except ValueError as exc:
            self._show_message("Render failed", str(exc), QMessageBox.Warning)
            return
        if context is None:
            return

        self.current_render_context = context
        self._render_context_page_id = getattr(spec, "page_id", None)
        self._activate_crop_context(spec, context)
        if context.get("view") != "3d" or context.get("crop_empty"):
            self._drop_pending_transition_for(spec)
        if context.get("crop_empty"):
            self._clear_enhancement_interaction()
            self._sync_enhancement_controls(spec)
            self._render_empty_crop()
            self._set_camera_view_visible(False)
            self._hide_slice_locator()
            return
        render_context = self._render_context_for_visual_flip(context)
        enhancement_state = self._enhancement_state(spec)
        if enhancement_state and context.get("view") == "3d":
            # ROI 去噪在后台线程跑；等待期间照常渲染缓存数据，不阻塞界面。
            self._schedule_enhancement_roi(context, spec, enhancement_state)
        if (quality == RenderQuality.EXACT
                and self._prepare_display_statistics(context, spec, enhancement_state)):
            self._sync_enhancement_controls(spec, context)
            self._sync_slice_locator(spec, context, quality)
            return
        display_fields = self._enhancement_display(
            context, spec,
            freeze_pending=quality == RenderQuality.EXACT,
            allow_compute=bool(self.__dict__.get("_enhancement_roi_disabled", False)),
        )
        active_display_fields = display_fields if display_fields and (
            display_fields["active"] or display_fields.get("independent")
            or tuple(display_fields["background_style"].get("colormap_range", (0.0, 1.0)))
            != (0.0, 1.0)
        ) else None
        self.ax_2d.set_axis_on()
        if preserve_2d_interaction and render_context.get("view") != "2d":
            preserve_2d_interaction = False
            self.plot_coordinate_tooltip.hide(redraw=False)
            self._clear_axis_crop_interaction(redraw=False)
        levels = self._get_display_levels()
        enhancement = self._enhancement_state(spec)
        mapping_mode = (enhancement["background"]["opacity_mode"] if enhancement
                        else self.page_render.get_display_style()["opacity_mode"])
        current_cmap = self.page_render.get_selected_cmap()
        # 必须与 _current_transfer_signature() 同构：这是 EXACT 刷新时判断“传输
        # 函数没变、可以整帧跳过”的依据，结构不一致会让判等永远失败。
        self._last_ui_transfer_signature = self._current_transfer_signature()

        if render_context["view"] == "3d":
            self.left_display_stack.setCurrentIndex(0)
            clip_ranges = render_context.get("clip_ranges")
            render_clip = None
            # 绘制比例给出的世界间距：三维网格、裁剪面与坐标轴盒共用同一份。
            world_spacing = self._drawing_spacing(render_context.get("full_shape"))
            if clip_ranges is not None:
                clip_shape = render_context.get(
                    "full_shape",
                    render_context["data"].shape,
                )
                render_clip = self.core.logical_to_render_bounds(
                    clip_ranges, clip_shape, spacing=world_spacing
                )

            volume_data = render_context["data"]
            stride = 1
            # Time scrubbing keeps the exact voxel grid: striding drops narrow
            # peaks, changes normalization/opacity distance and rebuilds the
            # scene on release. Interactive mapper sampling still limits cost.
            if (
                quality == RenderQuality.PREVIEW
                and active_display_fields is None
                and cause not in {RefreshCause.DATA_SOURCE, RefreshCause.TRANSFER_FUNCTION, RefreshCause.GEOMETRY, RefreshCause.OVERLAY}
                and render_context.get("data_bounds") is None
                and int(np.prod(volume_data.shape, dtype=np.int64)) > 2_500_000
            ):
                stride = max(
                    1,
                    int(np.ceil((np.prod(volume_data.shape) / 2_500_000.0) ** (1.0 / 3.0))),
                )
                volume_data = np.asfortranarray(volume_data[::stride, ::stride, ::stride], dtype=np.float32)

            # 插件倍率在数据之后计算：长度按渲染用的体素轴对齐，预览降采样与
            # 能量权重使用同一组索引。
            _, opacity_multiplier = self._plugin_render_context(
                render_context, stride=stride, energy_length=volume_data.shape[2]
            )

            self._restore_3d_camera_position()
            self._apply_pending_e_flip_camera()
            self._reset_volume_actor_transform()
            # 有待播入场时，从新体数据接进管线到入场启动结束之间不出图：标量条、相机
            # 复位、入场启动开头对旧入场的收尾都会顺手 render 一次，而揭示通道挂上之前
            # 体素全部可见，于是入场第一帧之前会闪一下完整数据体。入场第一帧与揭示通道
            # 都在 begin_volume_intro 里落定，退出这一段后本轮末尾的渲染照常出图；入场不
            # 播放时同样由它画出完整数据体。
            # 映射滑移的起点：上一页的显示数组必须在体数据接进管线之前取走。
            self._capture_pending_transition_display()
            hold_render = (
                getattr(self, "plotter", None)
                if (
                    self.__dict__.get("_pending_volume_intro", False)
                    or self.__dict__.get("_pending_volume_transition")
                    or self.__dict__.get("_pending_volume_migration")
                )
                else None
            )
            with _hold_plotter_render(hold_render):
                self.volume_session.render(
                    volume_data,
                    levels,
                    opac_mode=mapping_mode,
                    clip_ranges=render_clip,
                    show_axes=self.timeline_bar.switch_axes.isChecked(),
                    core_coords=render_context.get("coords", self.core.coords),
                    cmap=current_cmap,
                    quality=quality.value,
                    quality_config=self.render_quality,
                    data_bounds=render_context.get("data_bounds"),
                    full_shape=render_context.get("full_shape"),
                    spacing=world_spacing,
                    include_zero=bool(render_context.get("include_zero", False)),
                    opacity_multiplier=opacity_multiplier,
                    axis_titles=self._three_d_axis_titles(spec),
                    display_fields=active_display_fields,
                    display_token=self.__dict__.get("_enhancement_display_token"),
                    render=False,
                )
                pending_default_camera = self.__dict__.pop("_pending_default_camera", False)
                surfaces = self.__dict__.get("_active_surfaces")
                if getattr(surfaces, "pending_default_camera", False):
                    # 新接手的渲染面（新建视图、复用池子里的旧画布）第一次出体积。
                    surfaces.pending_default_camera = False
                    pending_default_camera = True
                if pending_default_camera:
                    # 新数据 / 新渲染面第一次出现体积后再取景：此时包围盒已就绪，默认视角
                    # 才正确。新画布的相机还停在 VTK 默认位置，不取景数据体整个在视野外。
                    # 裁剪 / 裁空开出的 V2 带着父视图相机姿态：同包围盒原样沿用，
                    # 包围盒变化只继承朝向并重新居中适配；没有快照才回到默认视角。
                    inherited = self._take_inherited_3d_camera(spec)
                    same_bounds = inherited is not None and inherited.get(
                        "bounds"
                    ) == self._render_bounds_signature(render_context)
                    if inherited is None or not self._apply_inherited_3d_camera(
                        inherited, same_bounds=same_bounds
                    ):
                        self._reset_3d_camera_to_default()
                # 取景落定之后再播放入场：粒子出发的散开范围比数据体大，不能参与取景。
                self._maybe_start_volume_intro()
                # 双视图定向迁移优先：条件不满足时它不消费单视图载荷，过渡照旧回退。
                self._maybe_start_volume_migration(render_context, spec)
                # 过渡同样等新页的体数据与取景落定之后再播。
                self._maybe_start_volume_transition(render_context, spec)
            self._capture_3d_camera_position()
            self._last_3d_spec = spec
            # 每个视图自己记着上一 3D 页：平铺切焦时用它判断「是不是同一页」。
            active_surfaces = self.__dict__.get("_active_surfaces")
            if active_surfaces is not None:
                active_surfaces.last_3d_spec = spec
            self._rendered_rotation_angle = float(self.rotation_angle)
            if (self._box_interacting
                    or self._orig_volume_opacity is not None):
                self._orig_volume_opacity = None
                self._dim_current_volume()
        elif render_context["view"] == self.PATH_SLICE_PAGE_KIND:
            self.left_display_stack.setCurrentIndex(1)
            self._clear_interactive_box()
            self._path_slices().render(spec, render_context)
        elif render_context["view"] == MAP_VIEW:
            # 冻结的二维结果：自己的坐标轴、轴名与色条，不带切片交互。
            self.left_display_stack.setCurrentIndex(1)
            self._clear_interactive_box()
            self._plugin_render_context(render_context)
            self._render_plugin_map_plot(render_context, spec)
        elif render_context["view"] == "2d":
            self.left_display_stack.setCurrentIndex(1)
            self._clear_interactive_box()
            # 切到 1D / 2D 时插件卡片不参与渲染，但要拿到当前视图/坐标上下文。
            self._plugin_render_context(render_context)
            axis_titles, axis_title_positions = self._render_2d_axis_titles(
                render_context, spec
            )
            preview_blitted = VisualEngine.render_2d_slice(
                self.ax_2d,
                self.canvas_2d,
                render_context["data"],
                render_context["slice_info"],
                levels,
                render_context.get("coords", self.core.coords),
                cmap=current_cmap,
                quality=quality,
                overlay_artists=self._active_2d_blit_artists(),
                axis_titles=axis_titles,
                axis_title_positions=axis_title_positions,
                display_fields=active_display_fields,
                aspect=self._drawing_aspect(
                    (render_context.get("slice_info") or {}).get("axis", 2)
                ),
            )
            if quality == RenderQuality.PREVIEW and preview_blitted:
                self._sync_active_2d_blit_background()
        else:
            self.left_display_stack.setCurrentIndex(1)
            self._clear_interactive_box()
            self._plugin_render_context(render_context)
            if render_context["view"] == "waterfall":
                self._render_waterfall_plot(render_context)
            elif render_context["view"] == "1d_comparison":
                self._render_1d_comparison_plot(render_context, spec)
            else:
                self._render_1d_plot(render_context, spec)

        if render_context["view"] == "3d":
            if self._can_show_interactive_box():
                self._rebuild_interactive_box()
            else:
                self._restore_volume_opacity_if_dimmed()
                self._clear_interactive_box()
        else:
            self._restore_volume_opacity_if_dimmed()
            self._clear_interactive_box()

        if not (preserve_2d_interaction and render_context["view"] == "2d"
                and preview_blitted):
            self._refresh_axis_crop_interaction(spec, context)

        # 「视角」只在真正显示 3D 场景时展开：目标状态不变时不会重播动画，
        self._sync_enhancement_controls(spec, context)
        if spec.page_kind == self.PATH_SLICE_PAGE_KIND:
            self._path_slices().sync_display_controls(spec)
        redraw_overlays = not (
            quality == RenderQuality.PREVIEW
            and render_context["view"] == "2d"
            and preview_blitted
        )
        self._draw_enhancement_regions(
            context, display_fields, redraw=redraw_overlays
        )
        # 体数据、框、标签与色带更新完之后只渲染一次；辅助对象自己不再 render。
        is_3d_view = render_context["view"] == "3d"
        plotter = getattr(self, "plotter", None)
        if is_3d_view and plotter is not None:
            plotter.render()
        # 因此时间轴拖动、色带调整等普通 3D 重绘不会让面板反复出现。
        self._set_camera_view_visible(is_3d_view)
        # 扩展卡片同样只在 3D 场景参与渲染；切回来时状态原样恢复。
        session = self._plugin_session()
        if session is not None and session.card_ids():
            session.set_cards_visible(is_3d_view)
        # 分析插件面板只在二维结果页显示，与 v1 卡片各管各的显隐。
        if session is not None and session.analysis_card_ids():
            session.set_analysis_cards_visible(render_context["view"] == "2d")
        if is_3d_view:
            # 相机快照 / E 轴翻转 / 程序恢复都已在上面落定，这里回读最终姿态。
            self._sync_camera_view_controls()
        path_controller = self._path_slices()
        if path_controller is not None and redraw_overlays:
            path_controller.redraw_draft()
        self._sync_slice_locator(spec, context, quality)
        if render_context.get("view") != "3d":
            # 这个视图已经换成二维 / 曲线页：历史 3D 页不再是「屏上的上一页」，
            # 之后若再绑定三维页也不该拿它去算过渡。
            active_surfaces = self.__dict__.get("_active_surfaces")
            if active_surfaces is not None:
                active_surfaces.last_3d_spec = None

    def on_result_page_closed(self, page_id):
        # 单页 / 分支删除的公共清理；源级关闭也复用同一套按页清理。
        payload = self.__dict__.get("_pending_volume_transition")
        if payload is not None and str(payload.get("page_id", "")) == str(page_id):
            self._pending_volume_transition = None
        migration = self.__dict__.get("_pending_volume_migration")
        if migration is not None and str(migration.get("page_id", "")) == str(page_id):
            self._pending_volume_migration = None
        last = self.__dict__.get("_last_3d_spec")
        if last is not None and str(getattr(last, "page_id", "")) == str(page_id):
            self._last_3d_spec = None
        # 每个视图各自记着自己的上一 3D 页：关页时一并清掉，避免复用视图时
        # 拿已删除页面去算过渡上下文。
        for surfaces in list((self.__dict__.get("_view_surfaces") or {}).values()):
            spec = getattr(surfaces, "last_3d_spec", None)
            if spec is not None and str(getattr(spec, "page_id", "")) == str(page_id):
                surfaces.last_3d_spec = None
        blurred = self.__dict__.get("_blurred_zoom_source")
        if isinstance(blurred, dict):
            blurred_spec = blurred.get("spec")
            if blurred_spec is not None and str(
                getattr(blurred_spec, "page_id", "")
            ) == str(page_id):
                self.__dict__.pop("_blurred_zoom_source", None)
        path_controller = self._path_slices()
        if path_controller is not None:
            path_controller.on_page_closed(page_id)
        self._forget_page_resources(page_id)
        self._forget_slice_locator_page(page_id)
        if self.active_page_spec is not None and self.active_page_spec.page_id == page_id:
            self._clear_enhancement_interaction()
            self._enhancement_cache = None
            self.current_render_context = None
            self._clear_axis_crop_interaction(redraw=False)
            self._reset_axis_title_interaction()

        if self.last_visual_page_id == page_id:
            fallback_spec = self.left_workspace.current_spec()
            if fallback_spec is None or fallback_spec.page_kind == "control_panel":
                fallback_spec = self.left_workspace.home_spec()
            if fallback_spec is not None and fallback_spec.page_kind != "control_panel":
                self.last_visual_page_id = fallback_spec.page_id
            else:
                self.last_visual_page_id = self.left_workspace.home_page_id

        self._discard_unreferenced_roi_scopes()
        manager = self.__dict__.get("source_manager")
        if manager is not None:
            manager.unregister_page(page_id)

    def closeEvent(self, event):
        if self.__dict__.get("agent_dialog") is not None:
            self.agent_dialog.reject()
        settings_dialog = self.settings_dialog
        if settings_dialog is not None:
            self.settings_dialog = None
            settings_dialog.close()
            settings_dialog.deleteLater()
        theme.changed.disconnect(self._on_theme_changed)
        self._clear_enhancement_interaction()
        self._save_splitter_sizes()
        workspace = self.__dict__.get("left_workspace")
        if workspace is not None:
            workspace.save_nav_width()
        toast_manager = self.__dict__.get("toast_manager")
        if toast_manager is not None:
            toast_manager.clear()
        update_controller = getattr(self, "update_controller", None)
        if update_controller is not None:
            update_controller.shutdown(wait_ms=2000)
        self.refresh_coordinator.shutdown(wait_ms=2000)
        self._computed_volume_cache.clear()
        self.backend_manager.clear_caches()
        if hasattr(self, "volume_session"):
            self.volume_session.clear(render=False)
        host = self.__dict__.get("_project_host")
        if host is not None:
            try:
                host.shutdown()
            except Exception:
                pass
        panel = self.__dict__.get("_plugin_panel")
        if panel is not None:
            try:
                panel.end_trials()
            except RuntimeError:
                # 面板已随设置窗口销毁。
                pass
        session = self.__dict__.get("plugin_session")
        if session is not None:
            # 让插件拿到 release()：卡片没卸下来、外部资源没关都会拖住进程退出。
            session.shutdown()
        self.view_controller.shutdown()
        self._teardown_camera_view_bindings()
        # 多视图包含已停靠的渲染面。在 Qt 销毁原生窗口前释放每个 VTK
        # 上下文，避免退出时由析构函数对失效的窗口调用 wglMakeCurrent。
        for surfaces in (*self._view_surfaces.values(), *self._surface_pool):
            try:
                surfaces.plotter.close()
            except RuntimeError:
                # 嵌入控件已被 Qt 回收。
                continue
        super().closeEvent(event)

    def _bind_view_path_slice(self, surfaces):
        """每个视图的二维画布各挂一份路径选点连接。"""
        controller = self._path_slices()
        if controller is None:
            return
        surfaces.canvas_2d.mpl_connect("button_press_event", controller.on_canvas_click)
        surfaces.canvas_2d.mpl_connect("button_press_event", controller.on_canvas_double_click)

    def _on_view_surfaces_activated(self, surfaces):
        """活动视图换了：路径选点按钮改挂到新视图的悬浮工具条上。"""
        controller = self._path_slices()
        if controller is None or getattr(controller, "button", None) is None:
            return
        overlay = surfaces.canvas_tool_overlay
        if overlay is not None:
            overlay.install_path_button(controller.button)

    def _teardown_camera_view_bindings(self):
        """窗口关闭时清掉「视角」新增的计时器与各渲染面上的 VTK 观察器。"""
        self._stop_camera_view_sync_timer()
        for surfaces in (*self.__dict__.get("_view_surfaces", {}).values(),
                         *self.__dict__.get("_surface_pool", ())):
            interactor = getattr(surfaces.plotter, "iren", None)
            if interactor is None:
                continue
            for observer_id in (surfaces.camera_observer_id, surfaces.camera_interaction_observer_id):
                if observer_id is None:
                    continue
                try:
                    interactor.remove_observer(observer_id)
                except Exception:
                    pass
            surfaces.camera_observer_id = None
            surfaces.camera_interaction_observer_id = None

    def _build_home_export_payload(self, raw_data, coords):
        if isinstance(raw_data, ScopedDataVolume):
            descriptor = raw_data.descriptor
            slices = descriptor.spatial_slices
            sample = raw_data.values
        else:
            clip_info = self._get_clip_slices()
            if clip_info is None:
                self._show_message(
                    "No slice configured",
                    "Please configure a slice or cut range first.",
                    QMessageBox.Warning,
                )
                return None
            slices, _ = clip_info
            sample = raw_data[slices[0], slices[1], slices[2], :]
        if not self.core.has_time_axis:
            sample = sample[..., 0]

        export_data = {
            "sample": np.asarray(sample, dtype=np.float32),
            "kx": np.asarray(coords["X"][slices[0]], dtype=np.float32),
            "ky": np.asarray(coords["Y"][slices[1]], dtype=np.float32),
            "E": np.asarray(coords["E"][slices[2]], dtype=np.float32),
        }
        assignment = getattr(self.__dict__.get("core"), "axis_assignment", None)
        if assignment is not None and assignment.has_scan and not assignment.is_time:
            export_data.update(self._time_interval_export_metadata(
                self.left_workspace.current_spec(), coords
            ))
        else:
            export_data["time"] = np.asarray(coords["delay"], dtype=np.float32)
        return "Save current slice cube", "slice_cube.mat", export_data

    def _build_axis_integral_export_payload(self, spec, raw_data, coords):
        is_crop = spec.page_kind == "axis_integral_crop"
        context_builder = (
            self._get_axis_integral_crop_export_context
            if is_crop
            else self._get_axis_integral_export_context
        )
        context = context_builder(spec, raw_data, coords)
        if context is None:
            return None
        return (
            "Save cropped axis-integral result" if is_crop else "Save axis-integral result",
            context["default_name"],
            context["export_data"],
        )

    def _1d_time_metadata(self, spec, coords):
        """1D 导出的时间／扫描元数据：键名与既有各页型保持一致。"""
        if not coords:
            return {}
        delay = coords.get("delay")
        if delay is None or len(delay) == 0:
            return {}
        assignment = getattr(self.__dict__.get("core"), "axis_assignment", None)
        if assignment is not None and assignment.has_scan and not assignment.is_time:
            return self._time_interval_export_metadata(spec, coords)
        if getattr(spec, "page_kind", None) == "energy_dos":
            t_low, t_up = self._time_indices_for_spec(spec)
            if t_up > t_low:
                return {
                    "time_range": np.asarray(
                        [delay[t_low], delay[t_up]], dtype=np.float64
                    )
                }
            return {"time": np.asarray([delay[t_low]], dtype=np.float64)}
        return {}

    def _build_1d_export_payload(
        self, spec, context, *, title=None, default_name=None,
        time_metadata=None, export_extras=None,
    ):
        """1D 数据导出的唯一入口：上下文 → Result1DModel → 载荷。"""
        try:
            model = self._result_1d_model_for_context(
                context,
                spec,
                time_metadata=time_metadata,
                export_extras=export_extras,
                default_export_name=default_name,
                export_dialog_title=title,
            )
        except (TypeError, ValueError) as exc:
            self._show_message("无法导出", str(exc), QMessageBox.Information)
            return None
        if model is None or not model.exportable_data:
            return None
        export_data, primary_x_key = build_1d_data_export_payload(model)
        self._export_primary_x_key = primary_x_key
        return model.export_dialog_title, model.default_export_name, export_data

    def _build_slice_dos_export_payload(self, spec, raw_data, coords):
        context = self._get_slice_dos_context(spec, raw_data, coords)
        if context is None:
            return None
        return self._build_1d_export_payload(
            spec,
            context,
            title="Save slice-integrated intensity",
            default_name="slice_dos.mat",
            time_metadata=self._1d_time_metadata(spec, coords),
        )

    def _build_snapshot_edc_export_payload(self, spec, context):
        return self._build_1d_export_payload(
            spec, context, title="Save EDC curve result", default_name="edc_curve.mat"
        )

    def _build_frozen_edc_curves_export_payload(self, spec, context, title):
        return self._build_1d_export_payload(
            spec,
            context,
            title=title,
            default_name=self._sanitize_filename_component(spec.title) + ".mat",
        )

    def _build_curve_comparison_export_payload(self, spec):
        if not self._can_export_curve_comparison(spec):
            return None
        context = self._get_curve_comparison_context(spec)
        if context is None:
            return None
        return self._build_frozen_edc_curves_export_payload(
            spec, context, "Save EDC comparison result"
        )

    def _build_edc_log_export_payload(self, spec):
        """带真实曲线的对数页：按屏幕展示的对数曲线导出，不再回退成原始页。"""
        if self._normalize_curve_snapshot(spec.params.get("base_curve")) is None:
            return None
        context = self._get_log_curve_context(spec)
        if context is None:
            return None
        return self._build_frozen_edc_curves_export_payload(
            spec, context, "Save EDC log curve result"
        )

    def _build_edc_export_payload(self, spec, raw_data, coords):
        context = self._get_edc_curve_context(spec, raw_data, coords)
        if context is None:
            return None
        return self._build_1d_export_payload(
            spec,
            context,
            title="Save EDC curve result",
            default_name="edc_curve.mat",
            time_metadata=self._1d_time_metadata(spec, coords),
        )

    def _build_derived_export_payload(self, spec, raw_data, coords):
        """派生结果页的数值导出：原始坐标排列的曲线族 + 来源元数据。

        与画面一致：屏幕上按 E 翻转显示的那一份不是导出的真值，导出始终写
        原始坐标排列的数据（E 翻转只影响显示与出版图）。
        """
        try:
            context = self._get_derived_render_context(spec)
        except ValueError as exc:
            self._show_message("Save failed", str(exc), QMessageBox.Warning)
            return None
        if context is None:
            return None

        descriptor = self._scope_for_spec(spec)
        if descriptor is not None and descriptor.is_full:
            descriptor = None
        k_axis_key = str(context.get("k_axis_key") or "")
        k_axis_index = {"X": 0, "Y": 1}.get(k_axis_key)
        k_values = np.asarray(context["k_values"], dtype=np.float64)
        energy = np.asarray(context["energy_axis"], dtype=np.float64)
        raw_curves = np.asarray(context["raw_curves"], dtype=np.float64)
        normalized = np.asarray(context["curves"], dtype=np.float64)
        k_slice = slice(None)
        e_slice = slice(None)
        if descriptor is not None:
            if k_axis_index is not None and k_values.size == descriptor.full_shape[k_axis_index]:
                k_slice = descriptor.spatial_slices[k_axis_index]
            if energy.size == descriptor.full_shape[2]:
                e_slice = descriptor.spatial_slices[2]

        export_data = {
            "k": np.asarray(k_values[k_slice], dtype=np.float32),
            "E": np.asarray(energy[e_slice], dtype=np.float32),
            "intensity": np.asarray(raw_curves[k_slice, e_slice], dtype=np.float32),
            "normalized_intensity": np.asarray(
                normalized[k_slice, e_slice], dtype=np.float32
            ),
        }
        if context.get("integrated_axis_label"):
            export_data["integrated_axis"] = np.asarray(
                [str(context["integrated_axis_label"])]
            )
        if context.get("integrated_range") is not None:
            export_data["integrated_range"] = np.asarray(
                context["integrated_range"], dtype=np.float32
            )
        if context.get("integrated_center") is not None:
            export_data["integrated_center"] = np.asarray(
                [float(context["integrated_center"])], dtype=np.float32
            )
        crop_rect = context.get("crop_rect")
        if crop_rect is not None:
            export_data["crop_rect"] = self._crop_rect_export_array(crop_rect)
        export_data["derived_plugin_id"] = np.asarray(
            [str(spec.params.get(DERIVED_PLUGIN_KEY) or "")]
        )
        export_data.update(self._time_interval_export_metadata(spec, coords))
        default_name = self._sanitize_filename_component(str(spec.title)) + ".mat"
        return "Save derived result", default_name, export_data

    def _build_second_derivative_3d_export_payload(self, context, coords):
        derivative_axis = int(context["derivative_axis"])
        derivative_label = self._second_derivative_axis_label(derivative_axis)
        descriptor = scoped_descriptor_from_array(context["data"])
        slices = (
            descriptor.spatial_slices
            if descriptor is not None
            else (slice(None),) * 3
        )
        export_data = {
            "sample": np.asarray(context["data"], dtype=np.float32),
            "kx": np.asarray(coords["X"][slices[0]], dtype=np.float32),
            "ky": np.asarray(coords["Y"][slices[1]], dtype=np.float32),
            "E": np.asarray(coords["E"][slices[2]], dtype=np.float32),
            "derivative_axis": np.asarray([derivative_label]),
        }
        t_low, t_up = context["source_t_indices"]
        assignment = getattr(self.__dict__.get("core"), "axis_assignment", None)
        if assignment is not None and assignment.has_scan and not assignment.is_time:
            export_data.update(self._time_interval_export_metadata(
                self.left_workspace.current_spec(), coords
            ))
        else:
            export_data["source_t_indices"] = np.asarray([t_low, t_up], dtype=np.int32)
            export_data["source_t_range"] = np.asarray(
                [coords["delay"][t_low], coords["delay"][t_up]], dtype=np.float32
            )
            export_data["source_t_index"] = np.asarray([t_low], dtype=np.int32)
            if coords.get("delay") is not None and len(coords["delay"]) > t_low:
                export_data["time"] = np.asarray([coords["delay"][t_low]], dtype=np.float32)
        return (
            "Save 3D second-derivative result",
            f"second_derivative_3d_{derivative_label}.mat",
            export_data,
        )

    def _build_second_derivative_2d_export_payload(self, context, raw_data, coords):
        axis_index = int(context["slice_info"].get("axis", -1))
        plot_axes = context.get("plot_axes")
        plot_bounds = (
            dict(context["plot_logical_bounds"])
            if context.get("plot_logical_bounds") is not None
            else None
        )
        sample = np.asarray(context["data"], dtype=np.float32)
        descriptor = raw_data.descriptor if isinstance(raw_data, ScopedDataVolume) else None
        if descriptor is not None and plot_axes is not None and plot_bounds is not None:
            axis_by_key = {"X": 0, "Y": 1, "E": 2}
            scope_rect = {
                "x_low": descriptor.axis_bounds(axis_by_key[plot_axes["x_key"]])[0],
                "x_up": descriptor.axis_bounds(axis_by_key[plot_axes["x_key"]])[1],
                "y_low": descriptor.axis_bounds(axis_by_key[plot_axes["y_key"]])[0],
                "y_up": descriptor.axis_bounds(axis_by_key[plot_axes["y_key"]])[1],
            }
            compact_bounds = self._intersect_plot_rects(plot_bounds, scope_rect)
            if compact_bounds is not None:
                x_offset = int(compact_bounds["x_low"]) - int(plot_bounds["x_low"])
                y_offset = int(compact_bounds["y_low"]) - int(plot_bounds["y_low"])
                sample = sample[
                    x_offset : x_offset
                    + int(compact_bounds["x_up"] - compact_bounds["x_low"])
                    + 1,
                    y_offset : y_offset
                    + int(compact_bounds["y_up"] - compact_bounds["y_low"])
                    + 1,
                ]
                plot_bounds = compact_bounds

        export_data = {
            "sample": sample,
            "E": np.asarray(coords["E"], dtype=np.float32),
        }
        if plot_axes is not None and plot_bounds is not None:
            y_low = int(plot_bounds["y_low"])
            y_up = int(plot_bounds["y_up"])
            export_data["E"] = np.asarray(
                coords[plot_axes["y_key"]][y_low:y_up + 1], dtype=np.float32
            )
            if axis_index == 0:
                export_data["ky"] = np.asarray(
                    coords[plot_axes["x_key"]][
                        int(plot_bounds["x_low"]):int(plot_bounds["x_up"]) + 1
                    ],
                    dtype=np.float32,
                )
            elif axis_index == 1:
                export_data["kx"] = np.asarray(
                    coords[plot_axes["x_key"]][
                        int(plot_bounds["x_low"]):int(plot_bounds["x_up"]) + 1
                    ],
                    dtype=np.float32,
                )
        elif axis_index == 0:
            export_data["ky"] = np.asarray(coords["Y"], dtype=np.float32)
        elif axis_index == 1:
            export_data["kx"] = np.asarray(coords["X"], dtype=np.float32)
        return "Save second-derivative result", "second_derivative.mat", export_data

    def _build_second_derivative_export_payload(self, spec, raw_data, coords):
        context = self._get_second_derivative_context(spec, raw_data, coords)
        if context is None:
            return None
        if context.get("view") == "3d":
            return self._build_second_derivative_3d_export_payload(context, coords)
        title, name, export_data = self._build_second_derivative_2d_export_payload(
            context, raw_data, coords
        )
        assignment = getattr(self.__dict__.get("core"), "axis_assignment", None)
        if assignment is not None and assignment.has_scan and not assignment.is_time:
            export_data.update(self._time_interval_export_metadata(spec, coords))
        return title, name, export_data

    def _build_energy_dos_export_payload(self, spec, raw_data, coords):
        context = self._get_energy_dos_context(spec, raw_data, coords)
        if context is None:
            return None
        extras = None
        if "clip_ranges" in spec.params:
            extras = {
                "clip_ranges": np.asarray(spec.params["clip_ranges"], dtype=np.float64)
            }
        return self._build_1d_export_payload(
            spec,
            context,
            title="Save Energy-DOS result",
            default_name="energy_dos.mat",
            time_metadata=self._1d_time_metadata(spec, coords),
            export_extras=extras,
        )

    def _crop_export_metadata(self, spec, context, coords):
        """Small scientific metadata for cropped exports; arrays stay cropped."""
        params = spec.params
        metadata = {}

        if spec.page_kind in {"axis_integral", "axis_integral_crop"}:
            resolved = context.get("integral_params") or {}
            axis_index = int(resolved.get("axis_index", params.get("axis_index", 0)))
            axis_info = self._axis_plot_info(axis_index)
            axis_key = {0: "X", 1: "Y", 2: "E"}.get(axis_index, "X")
            low, up = sorted((int(resolved.get("low", 0)), int(resolved.get("up", 0))))
            mid = int(resolved.get("mid", round((low + up) / 2)))
            metadata["integrated_axis"] = np.asarray([axis_info["integrated_axis_label"]])
            metadata["integrated_range"] = np.asarray(
                [
                    self.core.logical_to_physical(axis_key, low),
                    self.core.logical_to_physical(axis_key, up),
                ],
                dtype=np.float32,
            )
            metadata["integrated_center"] = np.asarray(
                [self.core.logical_to_physical(axis_key, mid)], dtype=np.float32
            )
        if context.get("integrated_axis_label") is not None:
            metadata["integrated_axis"] = np.asarray([str(context["integrated_axis_label"])])
        if context.get("integrated_range") is not None:
            metadata["integrated_range"] = np.asarray(context["integrated_range"], dtype=np.float32)
        if "derivative_axis" in context:
            metadata["derivative_axis"] = np.asarray(
                [self._second_derivative_axis_label(context["derivative_axis"])]
            )
        for range_key in ("kx_range", "ky_range"):
            if context.get(range_key) is not None:
                metadata[range_key] = np.asarray(context[range_key], dtype=np.float32)

        delay = coords.get("delay")
        assignment = getattr(self.__dict__.get("core"), "axis_assignment", None)
        non_time_scan = assignment is not None and assignment.has_scan and not assignment.is_time
        if non_time_scan:
            metadata.update(self._time_interval_export_metadata(spec, coords))
        elif delay is not None and len(delay) > 0:
            is_time_series = context.get("view") == "1d" and "energy" not in str(
                context.get("xlabel", "")
            ).lower()
            if not is_time_series:
                t_low, t_up = self._time_indices_for_spec(spec)
                if t_up > t_low:
                    metadata.update(self._time_interval_export_metadata(spec, coords))
                else:
                    metadata["source_t_index"] = np.asarray([t_low], dtype=np.int32)
                    metadata["time"] = np.asarray([delay[t_low]], dtype=np.float32)
        return metadata

    def _build_export_payload(self, spec, raw_data, coords):
        self._export_primary_x_key = None
        if spec.params.get("crop_regions"):
            context = self._compute_render_context(spec)
            if context is None or context.get("crop_empty"):
                self._show_message("无法导出", "当前裁剪范围内没有有效数据。", QMessageBox.Information)
                return None
            if context.get("view") in {"1d", "1d_comparison"}:
                # 裁剪／裁空后的 1D 页同样走模型：键名、范围与冻结元数据不丢。
                return self._build_1d_export_payload(
                    spec,
                    context,
                    title="导出裁剪结果",
                    default_name=self._sanitize_filename_component(spec.title) + ".mat",
                    time_metadata=self._1d_time_metadata(spec, coords),
                )
            payload = export_cropped_context(context)
            for key, value in self._crop_export_metadata(spec, context, coords).items():
                payload.setdefault(key, value)
            return "导出裁剪结果", self._sanitize_filename_component(spec.title) + ".mat", payload
        if spec.page_kind == self.COMPARISON_PAGE_KIND:
            return self._build_curve_comparison_export_payload(spec)
        if spec.page_kind == "home":
            return self._build_home_export_payload(raw_data, coords)
        elif spec.page_kind in {"axis_integral", "axis_integral_crop"}:
            return self._build_axis_integral_export_payload(spec, raw_data, coords)
        elif spec.page_kind == "slice_dos":
            return self._build_slice_dos_export_payload(spec, raw_data, coords)
        elif spec.page_kind == "edc_curve":
            return self._build_edc_export_payload(spec, raw_data, coords)
        elif spec.page_kind == self.LOG_1D_PAGE_KIND:
            return self._build_edc_log_export_payload(spec)
        elif spec.page_kind == self.PATH_SLICE_PAGE_KIND:
            context = self._compute_render_context(spec)
            return self._path_slices().export_payload(spec, context) if context is not None else None
        elif spec.page_kind == self.PLUGIN_DERIVED_PAGE_KIND:
            return self._build_derived_export_payload(spec, raw_data, coords)
        elif spec.page_kind == "second_derivative":
            return self._build_second_derivative_export_payload(spec, raw_data, coords)
        elif spec.page_kind == self.PLUGIN_CURVE_PAGE_KIND:
            return self._build_plugin_curve_export_payload(spec)
        elif spec.page_kind == self.PLUGIN_CURVES_PAGE_KIND:
            return self._build_plugin_curves_export_payload(spec)
        elif spec.page_kind == self.PLUGIN_MAP_PAGE_KIND:
            return self._build_plugin_map_export_payload(spec)

        else:
            return self._build_energy_dos_export_payload(spec, raw_data, coords)

    def _build_plugin_curve_export_payload(self, spec):
        """插件分析结果导出：走与其它 1D 页相同的模型路径。"""
        snapshot = self._normalize_curve_snapshot(spec.params.get("base_curve"))
        if snapshot is None:
            self._show_message("无法导出", "该插件结果页没有可用的曲线数据。", QMessageBox.Information)
            return None
        context = self._get_plugin_curve_context(spec)
        if context is None:
            return None
        core = self.__dict__.get("core")
        extras = {
            "x_label": np.asarray([str(snapshot.get("xlabel") or "")]),
            "source_title": np.asarray([str(snapshot.get("source_title") or "")]),
        }
        analysis = dict(spec.params.get("plugin_analysis") or {})
        for key in ("plugin_id", "plugin_version", "snapshot_id", "data_generation", "scope_id"):
            if key in analysis:
                extras[key] = np.asarray([analysis[key]])
        return self._build_1d_export_payload(
            spec,
            context,
            title="导出分析结果",
            default_name=f"{self._sanitize_filename_component(spec.title)}.mat",
            time_metadata=self._time_interval_export_metadata(
                spec, getattr(core, "coords", {}) or {}
            ),
            export_extras=extras,
        )

    def _build_plugin_curves_export_payload(self, spec):
        """插件曲线组导出：通用曲线组布局，不是多选区 EDC 的专用接口。"""
        context = self._get_plugin_curves_context(spec)
        if context is None:
            self._show_message("无法导出", "该插件结果页没有可用的曲线组快照。", QMessageBox.Information)
            return None
        snapshot = normalize_curves(spec.params) or {}
        extras = {"x_label": np.asarray([str(snapshot.get("xlabel") or "")])}
        analysis = dict(spec.params.get("plugin_analysis") or {})
        for key in ("plugin_id", "plugin_version", "snapshot_id", "data_generation", "scope_id"):
            if key in analysis:
                extras[key] = np.asarray([analysis[key]])
        return self._build_1d_export_payload(
            spec,
            context,
            title="导出曲线组结果",
            default_name=f"{self._sanitize_filename_component(spec.title)}.mat",
            export_extras=extras,
        )

    def _build_plugin_map_export_payload(self, spec):
        """插件二维结果导出：首行 y、首列 x 的网格；物理量由页面声明。"""
        snapshot = normalize_map(spec.params)
        if snapshot is None:
            self._show_message("无法导出", "该二维结果页没有可用的快照。", QMessageBox.Information)
            return None
        payload, primary_x_key = map_data_payload(snapshot)
        self._export_primary_x_key = primary_x_key
        name = f"{self._sanitize_filename_component(spec.title)}.mat"
        return "导出二维结果", name, payload

    def export_current_result(self):
        spec = self.left_workspace.current_spec()
        if spec is None or spec.page_kind == "control_panel":
            return
        comparison_export = self._can_export_curve_comparison(spec)
        snapshot_export = bool(
            (spec.page_kind == "edc_curve" and spec.params.get("base_curve"))
            or comparison_export
            or self._can_export_edc_log(spec)
            # 插件结果页是冻结快照：换数据或关掉来源页后仍可导出。
            or spec.page_kind in (
                self.PLUGIN_CURVE_PAGE_KIND,
                self.PLUGIN_CURVES_PAGE_KIND,
                self.PLUGIN_MAP_PAGE_KIND,
            )
        )
        if self.core.raw_data is None and not snapshot_export:
            return
        if spec.page_kind == self.COMPARISON_PAGE_KIND and not comparison_export:
            self._show_message(
                "无法导出数据",
                "比较页暂不导出叠加曲线数据，请使用左侧视图保存导出图片。",
                QMessageBox.Information,
            )
            return

        if snapshot_export:
            raw_data = None
            coords = (
                {} if "source_scope_metadata" in spec.params
                else getattr(self.core, "coords", {}) or {}
            )
        else:
            raw_data, coords = self._get_display_state_for_spec(spec)
            if raw_data is None or coords is None:
                return

        payload = self._build_export_payload(spec, raw_data, coords)
        if payload is None:
            return
        title, default_name, export_data = payload
        if "source_scope_metadata" in spec.params:
            export_data.update(copy.deepcopy(spec.params["source_scope_metadata"] or {}))
        else:
            export_data.update(
                self._scope_export_metadata(self._scope_for_spec(spec), coords)
            )
        self._export_allow_tabular = (
            # 插件曲线组与二维网格有自己的精确表格写出。
            spec.page_kind in (self.PLUGIN_CURVES_PAGE_KIND, self.PLUGIN_MAP_PAGE_KIND)
            or (
                spec.page_kind != self.COMPARISON_PAGE_KIND
                and My3DAnalyzer._find_tabular_primary(export_data)[0] is not None
            )
        )

        path = self._choose_export_path(title, default_name)
        if path:
            if (spec.page_kind in (self.PLUGIN_CURVES_PAGE_KIND, self.PLUGIN_MAP_PAGE_KIND)
                    and str(path).lower().endswith((".csv", ".txt"))):
                # 冻结快照的精确表格：逐点写回，NaN 仍是 nan。
                from bandscope.app.result_export_operations import write_snapshot_table
                try:
                    write_snapshot_table(spec, path)
                except Exception as exc:
                    self._show_message("无法导出", str(exc), QMessageBox.Warning)
                    return
                self._toast_success("数据已导出", os.path.basename(path))
                return
            self._save_dict_to_path(
                path,
                export_data,
                primary_x_key=self.__dict__.get("_export_primary_x_key"),
            )
            self._toast_success("数据已导出", os.path.basename(path))


# 渲染面属性装在类上：读的是当前活动视图那一套渲染面。
install_surface_properties(My3DAnalyzer)
# 交互对象（盒框、选框、增强框、旋转预览角）与工具条按钮按视图持有。
install_interaction_properties(My3DAnalyzer)
