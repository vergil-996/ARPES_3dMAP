# -*- coding: utf-8 -*-
"""builtin.export 出版图导出对话框：图片样式面板（迁移自 exporting/publication_dialog）。

图片交互约定（plan v2 §4.1/§4.2）：

- 面板只打开一个实例；打开时冻结快照，顶部展示来源页/帧与结果类型。
- 卡片与大图预览由同一份快照、同一 renderer 生成，仅 dpi 不同。
- 点击卡片或微调只改草稿；“导出此预览”在写入成功后提交该视图族偏好；
  取消/保存失败不提交草稿、不改变左侧状态。
- “更新预览”重新冻结主页面科学状态；预览期间主页面变化只提示、不静默
  换数据。
- 2D/1D 预览在串行 worker 线程渲染（独立 Figure/Agg）；3D 预览在 GUI
  线程用独立 off-screen 场景渲染（Windows/VTK 安全）。
"""
from __future__ import annotations

import io
import copy
import json
import weakref
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any, Dict, Optional, Tuple

from PyQt5.QtCore import QObject, QRunnable, QSignalBlocker, QSize, Qt, QThreadPool, QTimer, pyqtSignal, pyqtSlot
from PyQt5.QtGui import QColor, QCursor, QIcon, QPainter, QPixmap
from PyQt5.QtWidgets import (
    QApplication,
    QButtonGroup,
    QCheckBox,
    QComboBox,
    QDialog,
    QDoubleSpinBox,
    QFrame,
    QGridLayout,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMessageBox,
    QPushButton,
    QScrollArea,
    QSpinBox,
    QSplitter,
    QTabWidget,
    QToolButton,
    QVBoxLayout,
    QWidget,
)

from bandscope.contracts.services import CORE_EXPORT, CORE_SHELL, CORE_WORKSPACE
from bandscope.core.i18n import LANGUAGES, tr
from bandscope.exporting.publication_text import figure_snapshot, resolve_language
from bandscope.ui.file_dialogs import RememberingFileDialog as QFileDialog
from bandscope.ui.ui_controls import ChevronComboBox
import bandscope.ui.theme as theme
from bandscope.exporting.publication_export import (
    ExportError,
    capture_snapshot,
    commit_style,
    committed_style_for,
    default_filename,
    output_options_for,
    persist_output_options,
    render_and_save,
)
from bandscope.exporting.publication_models import (
    AXIS_LABEL_OVERRIDE_KEYS,
    FAMILY_FORMATS,
    ENGLISH_FONTS,
    CHINESE_FONTS,
    DRAGGABLE_TEXT_IDS,
    FONT_DEFAULTS,
    TITLE_GAP_DEFAULT_MM,
    OutputOptions,
    auto_axis_labels,
    overrides_signature,
    styles_for_family,
    validate_overrides,
)
from bandscope.exporting.publication_renderers import (
    RENDER_LOCK,
    RenderError,
    _copy_text_to_figure,
    _draggable_text_artists,
    background_kwargs,
    default_colorbar_center,
    colorbar_preview_geometry,
    default_orientation_center,
    render_snapshot,
)
from bandscope.exporting.orientation_preview import OrientationPreviewLabel
from bandscope.exporting.illustrator_export import IllustratorError, illustrator_available
from bandscope.exporting.curve_presentation import (
    Figure1DPresentation, PublicationSession,
    load_presentation, save_presentation,
)
from .curve_style_editor import CurveStyleEditor
from bandscope.core.view_recipe import RecipeError, sidecar_path
from bandscope.exporting.recipe_export import export_pair

CARD_DPI = 80          # 卡片预览 dpi（完整数据、较低像素）
LARGE_DPI = 150        # 大图预览 dpi（与正式文件同一排版）
CACHE_LIMIT = 16

CHECKER_TILE = 8               # 棋盘格边长（px）
CHECKER_LIGHT = "#FFFFFF"      # 透明区域的显示底：白格
CHECKER_DARK = "#DCDCDC"       # 与白格交替的浅灰格


class _MutableSettings:
    """无宿主设置时的内存偏好替身（QSettings 风格）。"""

    def __init__(self):
        self._data = {}

    def value(self, key, default=None, type=None):
        if key not in self._data:
            return default
        value = self._data[key]
        if type is str:
            return str(value)
        if type is not None:
            try:
                return type(value)
            except (TypeError, ValueError):
                return value
        return value

    def setValue(self, key, value):
        self._data[key] = value

    def remove(self, key):
        self._data.pop(key, None)

    def allKeys(self):
        return list(self._data)


class _SettingsStoreAdapter:
    """把 PluginSettingsStore(get/set/delete) 适配成 QSettings 风格的 value/setValue/remove。"""

    def __init__(self, store):
        self._store = store

    def value(self, key, default=None, type=None):
        raw = self._store.get(key, None)
        if raw is None:
            return default
        if type is str:
            return str(raw)
        if type is not None:
            try:
                return type(raw)
            except (TypeError, ValueError):
                return raw
        return raw

    def setValue(self, key, value):
        self._store.set(key, value)

    def remove(self, key):
        delete = getattr(self._store, "delete", None)
        if callable(delete):
            delete(key)
        else:
            self._store.set(key, None)

    def allKeys(self):
        keys = getattr(self._store, "keys", None)
        if callable(keys):
            try:
                return list(keys())
            except Exception:
                return []
        return []


class _DialogHostState:
    """按宿主（父窗口/插件上下文）隔离的会话内状态，替代对 1.x 窗口私有字段的读写。"""

    def __init__(self):
        self.save_view_recipe = True
        self.restored_publication = {}
        self.session = PublicationSession()


_HOST_STATES = weakref.WeakKeyDictionary()


def _host_state_for(owner):
    if owner is None:
        return _DialogHostState()
    try:
        state = _HOST_STATES.get(owner)
        if state is None:
            state = _DialogHostState()
            _HOST_STATES[owner] = state
        return state
    except TypeError:
        return _DialogHostState()


def _coerce_settings(settings, ctx):
    if settings is not None:
        return settings
    if ctx is not None:
        try:
            store = ctx.settings_store()
        except Exception:
            store = None
        if store is not None:
            if hasattr(store, "value") and hasattr(store, "setValue"):
                return store
            return _SettingsStoreAdapter(store)
    return _MutableSettings()

def _checkerboard_pixmap(width: int, height: int) -> QPixmap:
    """生成棋盘格底图，用来在界面上标示导出图的透明区域。

    只作用于预览显示——写出的 PNG/PDF 始终是真正的透明背景。
    """
    board = QPixmap(max(1, int(width)), max(1, int(height)))
    board.fill(QColor(CHECKER_LIGHT))
    painter = QPainter(board)
    try:
        painter.setPen(Qt.NoPen)
        painter.setBrush(QColor(CHECKER_DARK))
        for y in range(0, board.height(), CHECKER_TILE):
            for x in range(0, board.width(), CHECKER_TILE):
                if ((x // CHECKER_TILE) + (y // CHECKER_TILE)) % 2:
                    painter.drawRect(x, y, CHECKER_TILE, CHECKER_TILE)
    finally:
        painter.end()
    return board


def _composite_preview(pixmap: QPixmap, transparent: bool) -> QPixmap:
    """透明预览合成到棋盘格上，否则原样返回。"""
    if not transparent or not pixmap.hasAlphaChannel():
        return pixmap
    board = _checkerboard_pixmap(pixmap.width(), pixmap.height())
    painter = QPainter(board)
    try:
        painter.drawPixmap(0, 0, pixmap)
    finally:
        painter.end()
    return board


def _draggable_preview_layers(fig, options, *, include_colorbar=True):
    """同一 Figure 分离静态底图、可拖动文字、方向标和色条层。"""
    marker = next((ax for ax in fig.axes if ax.get_label() == "orientation"), None)
    cbar = next((ax for ax in fig.axes if ax.get_label() == "publication-colorbar"), None)
    if not include_colorbar:
        cbar = None
    with RENDER_LOCK:
        fig.canvas.draw()
        texts = _draggable_text_artists(fig)
        if marker is None and cbar is None and not texts:
            return None
        result = {}
        geometry = colorbar_preview_geometry(fig) if cbar is not None else None
        artists = list(fig.axes) + list(fig.texts) + list(fig.legends) + list(fig.artists)
        visibility = [(artist, artist.get_visible()) for artist in artists]
        text_visibility = [(artist, artist.get_visible()) for artist in texts.values()]
        try:
            for artist in (marker, cbar, *texts.values()):
                if artist is not None:
                    artist.set_visible(False)
            background = io.BytesIO()
            fig.savefig(background, format="png", dpi=int(fig.get_dpi()),
                        **background_kwargs(options))
            result["background"] = background.getvalue()
            for name, target in (("colorbar", cbar), ("orientation", marker)):
                if target is None:
                    continue
                for artist, _visible in visibility:
                    artist.set_visible(artist is target)
                overlay = io.BytesIO()
                fig.savefig(overlay, format="png", dpi=int(fig.get_dpi()),
                            transparent=True, facecolor="none")
                if name == "colorbar":
                    result[name] = (*geometry, overlay.getvalue())
                else:
                    rect = tuple(float(v) for v in marker.get_position().bounds)
                    result[name] = (rect, overlay.getvalue())
            for name, artist in texts.items():
                copied = _copy_text_to_figure(fig, artist)
                try:
                    for target, _visible in visibility:
                        target.set_visible(False)
                    copied.set_visible(True)
                    fig.canvas.draw()
                    box = copied.get_window_extent()
                    canvas = fig.bbox
                    rect = (
                        (box.x0 - canvas.x0) / canvas.width,
                        (box.y0 - canvas.y0) / canvas.height,
                        box.width / canvas.width, box.height / canvas.height,
                    )
                    overlay = io.BytesIO()
                    fig.savefig(overlay, format="png", dpi=int(fig.get_dpi()),
                                transparent=True, facecolor="none")
                    result[name] = (rect, overlay.getvalue())
                finally:
                    copied.remove()
            return result
        finally:
            for artist, visible in (*visibility, *text_visibility):
                artist.set_visible(visible)


def _orientation_preview_layers(fig, options):
    layers = _draggable_preview_layers(fig, options, include_colorbar=False)
    if layers is None or "orientation" not in layers:
        return None
    rect, overlay = layers["orientation"]
    return rect, layers["background"], overlay


# ---------------------------------------------------------------------------
# 预览 worker（仅 2D/1D；3D 在 GUI 线程渲染）
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class _CurvePreview:
    """与当前预览一起缓存排版尺寸，避免按缩略图像素反推高度。"""
    height_mm: float
    layers: Optional[dict]


class _PreviewSignals(QObject):
    done = pyqtSignal(object, int, bytes, object)  # key, revision, png bytes, drag layers
    failed = pyqtSignal(object, int, str)


class _PreviewTask(QRunnable):
    def __init__(self, key, revision, snapshot, style, overrides, options, dpi, presentation=None):
        super().__init__()
        self.key = key
        self.revision = revision
        self.snapshot = snapshot
        self.style = style
        self.overrides = overrides
        self.options = options
        self.dpi = dpi
        self.presentation = presentation.clone() if presentation is not None else None
        self.signals = _PreviewSignals()

    @pyqtSlot()
    def run(self):
        try:
            kwargs = {"presentation": self.presentation} if self.presentation is not None else {}
            fig = render_snapshot(self.snapshot, self.style, self.overrides, self.options,
                                  dpi=self.dpi, **kwargs)
            try:
                buffer = io.BytesIO()
                fig.savefig(
                    buffer, format="png", dpi=int(fig.get_dpi()),
                    **background_kwargs(self.options, fig),
                )
                payload = buffer.getvalue()
                layers = _draggable_preview_layers(fig, self.options) if self.dpi == LARGE_DPI else None
                if self.dpi == LARGE_DPI and self.snapshot.payload.get("curve_view"):
                    layers = _CurvePreview(float(fig.get_figheight()) * 25.4, layers)
            finally:
                fig.clear()
        except Exception as exc:  # noqa: BLE001 - 结果通过信号回 GUI 线程
            self.signals.failed.emit(self.key, self.revision, str(exc))
            return
        self.signals.done.emit(self.key, self.revision, payload, layers)


# ---------------------------------------------------------------------------
# 样式卡片
# ---------------------------------------------------------------------------


class _WheelSpinBox(QSpinBox):
    """滚轮直接调节的百分比输入框：悬停滚动即改值，无需先点击聚焦。"""

    def wheelEvent(self, event):
        if not self.hasFocus():
            self.setFocus(Qt.MouseFocusReason)
        super().wheelEvent(event)


class _WheelDoubleSpinBox(QDoubleSpinBox):
    """滚轮直接调节的小数输入框：悬停滚动即改值，无需先点击聚焦。"""

    def wheelEvent(self, event):
        if not self.hasFocus():
            self.setFocus(Qt.MouseFocusReason)
        super().wheelEvent(event)


class _StyleCard(QToolButton):
    def __init__(self, style, parent=None):
        super().__init__(parent)
        self.style = style
        self.setCheckable(True)
        self.setToolButtonStyle(Qt.ToolButtonTextUnderIcon)
        self.setFixedSize(108, 128)
        if style.view_family == "1d":
            self.setFixedSize(108, 116)
        self.setCursor(Qt.PointingHandCursor)
        self._base_text = style.name
        self._tuned = False
        self._preview_error = ""
        self.setText(self._base_text)
        self._apply_qss(False)
        self.toggled.connect(self._apply_qss)

    def _apply_qss(self, checked):
        border = theme.TEXT_2 if checked else theme.BORDER_HEX
        background = theme.ACCENT_SOFT if checked else theme.BG_1
        self.setStyleSheet(
            "QToolButton {"
            f" background-color: {background}; color: {theme.TEXT_1};"
            f" border: 1px solid {border}; border-radius: 6px;"
            " padding: 6px; font-size: 10px; font-weight: 500; }"
            f"QToolButton:hover {{ border: 1px solid {theme.TEXT_2}; }}"
        )

    def set_tuned(self, tuned: bool):
        self._tuned = tuned
        suffix = " · 失败" if self._preview_error else (" · 已微调" if tuned else "")
        self.setText(tr(self._base_text) + tr(suffix, scope="builtin.export"))

    def retranslate_ui(self):
        self.set_tuned(self._tuned)

    def set_error(self, message: str):
        self._preview_error = message
        self.setIcon(QIcon())
        self.setToolTip(f"此样式缩略图生成失败：{message}")
        self.set_tuned(self._tuned)

    def set_preview(self, pixmap: Optional[QPixmap]):
        if pixmap is None or pixmap.isNull():
            return
        if self._preview_error:
            self._preview_error = ""
            self.setToolTip("")
            self.set_tuned(self._tuned)
        size = (88, 68) if self.style.view_family == "1d" else (88, 78)
        scaled = pixmap.scaled(*size, Qt.KeepAspectRatio, Qt.SmoothTransformation)
        self.setIconSize(scaled.size())
        self.setIcon(QIcon(scaled))


# ---------------------------------------------------------------------------
# 主面板
# ---------------------------------------------------------------------------


class PublicationExportDialog(QDialog):
    """单实例样式选择面板。由主窗口持有并按需重建快照。"""

    def __init__(self, parent=None, ctx=None, *, settings=None, host=None):
        super().__init__(parent)
        self._ctx = ctx
        self.settings = _coerce_settings(settings, ctx)
        self._host_state = _host_state_for(
            host if host is not None else (ctx if ctx is not None else parent)
        )
        self.setWindowTitle("数据导出 · 截图样式")
        self.setModal(False)
        self.resize(1080, 820)
        self.apply_theme()

        self.snapshot = None
        self._page_languages: Dict[str, str] = {}
        self._image_drafts: Dict[str, Tuple[str, Dict[str, Any]]] = {}
        self._draft_style_id: Optional[str] = None
        self._draft_overrides: Dict[str, Any] = {}
        self.presentation = Figure1DPresentation()
        self._page_style_drafts = {}
        self._editor_valid = True
        self._committed_overrides: Dict[str, Dict[str, Any]] = {}
        self._preview_cache: Dict[Tuple, bytes] = {}
        self._orientation_previews = {}
        self._preview_revision = 0
        self._big_ready = False
        self._curve_height_mm = None
        self._busy_3d = False
        self._pending_regenerate = False
        self._fit_to_window = True
        # 用户是否手动动过色带中心；未动过时中心值随布局默认自动刷新
        self._center_dirty = False
        self._orientation_position_dirty = False
        self._orientation_drag_active = False
        self._colorbar_drag_active = False
        self._annotation_drag_active = None
        # 色带几何参数按位置（right/left/top/bottom）分别记忆：切换位置时
        # 收存旧位置的一套、换入新位置的一套；导出/提交/换样式/换快照/关闭时清空
        self._cbar_pos_memory: Dict[str, Dict[str, Any]] = {}
        self._cbar_pos_current = "right"

        self._pool = QThreadPool(self)
        self._pool.setMaxThreadCount(1)

        self._debounce = QTimer(self)
        self._debounce.setSingleShot(True)
        self._debounce.setInterval(200)
        self._debounce.timeout.connect(self._regenerate_previews)

        self._build_ui()

    def apply_theme(self):
        self.setStyleSheet(
            f"QDialog {{ background-color: {theme.BG_0}; }}"
            f"QLabel {{ color: {theme.TEXT_1}; background: transparent; }}"
            f"QCheckBox {{ color: {theme.TEXT_1}; spacing: 6px; }}"
            f"QLineEdit, QComboBox, QSpinBox, QDoubleSpinBox {{"
            f" color: {theme.TEXT_1}; background-color: {theme.BG_3};"
            f" border: 1px solid {theme.BORDER_HEX}; border-radius: 5px; padding: 2px 6px; }}"
            "QComboBox { color: palette(text); }"
            f"QComboBox QAbstractItemView {{ color: palette(text); background-color: {theme.BG_2};"
            " selection-color: palette(text); }"
        )

    # ------------------------------------------------------- 2.0 宿主契约接口

    def _resolve_service(self, service_id):
        if self._ctx is None:
            return None
        try:
            return self._ctx.get_service(service_id, required=False)
        except Exception:
            return None

    @property
    def session(self):
        return self._host_state.session

    def set_restored_publication(self, publication):
        self._host_state.restored_publication = copy.deepcopy(dict(publication or {}))

    def _restored_publication_for(self, page_id):
        if self.snapshot is not None and self.snapshot.source_page_id == page_id:
            restored = getattr(self.snapshot, "restored_publication", None)
            if restored:
                return restored
        return self._host_state.restored_publication.get(page_id, {}) or {}

    def show_message(self, title, text, icon=None):
        shell = self._resolve_service(CORE_SHELL)
        if shell is not None:
            try:
                message = f"{title}：{text}" if title else str(text)
                shell.show_toast("info", message)
            except Exception:
                pass

    def sanitize_save_path(self, path, selected_filter=""):
        from bandscope.exporting import tabular_export
        return tabular_export.sanitize_save_path(path, selected_filter)

    def update_screenshot_tooltip(self):
        return None

    def toast_success(self, title, path):
        shell = self._resolve_service(CORE_SHELL)
        if shell is not None:
            try:
                shell.show_toast("info", f"{title}：{path}")
            except Exception:
                pass

    def _capture_snapshot(self):
        """经 IExportService / 公开契约抓取当前活动页面的出版图快照（不反射宿主字段）。"""
        service = self._resolve_service(CORE_EXPORT)
        if service is None:
            raise ExportError("导出服务不可用，无法抓取出版图快照。")
        workspace = self._resolve_service(CORE_WORKSPACE)
        page = None
        if workspace is not None:
            try:
                page = workspace.active_page()
            except Exception:
                page = None
        page_id = str(getattr(page, "page_id", "") or "")
        if not page_id:
            raise ExportError("当前没有可导出的活动页面。")
        capture = getattr(service, "capture_publication_snapshot", None)
        if callable(capture):
            return capture(page_id)
        from .service import publication_snapshot_from_data
        get_page = getattr(workspace, "get_page", None)
        page = get_page(page_id) if callable(get_page) else page
        if page is None:
            raise ExportError(f"页面不存在：{page_id}")
        data = service.capture_page_snapshot(page_id)
        return publication_snapshot_from_data(page, data)

    # ------------------------------------------------------------------ UI

    def _build_ui(self):
        layout = QVBoxLayout(self)
        layout.setContentsMargins(18, 12, 18, 12)
        layout.setSpacing(9)

        self.body_splitter = QSplitter(Qt.Horizontal, self)
        self.preview_host = QFrame(self.body_splitter)
        self.preview_host_layout = QVBoxLayout(self.preview_host)
        self.preview_host_layout.setContentsMargins(0, 0, 14, 0)
        self.preview_host_layout.setSpacing(8)
        self.body_splitter.addWidget(self.preview_host)
        self.settings_tabs = QTabWidget()
        self.settings_tabs.setObjectName("publicationSettings")
        self.settings_tabs.setStyleSheet(
            "QTabWidget#publicationSettings::pane { border: none; }"
            f"QTabWidget#publicationSettings > QTabBar::tab {{ background: {theme.BG_2};"
            f" color: {theme.TEXT_2}; padding: 8px 20px; margin-right: 4px; }}"
            f"QTabWidget#publicationSettings > QTabBar::tab:selected {{ background: {theme.BG_1};"
            f" color: {theme.TEXT_1}; border-bottom: 2px solid {theme.ACCENT}; }}"
        )
        self.settings_tabs.tabBar().setExpanding(True)
        self.options_scroll = QScrollArea()
        self.options_scroll.setWidgetResizable(True)
        self.options_scroll.setFrameShape(QFrame.NoFrame)
        self.options_container = QWidget(self.options_scroll)
        self.options_layout = QVBoxLayout(self.options_container)
        self.options_layout.setContentsMargins(4, 4, 4, 0)
        self.options_layout.setSpacing(13)
        self.options_scroll.setWidget(self.options_container)
        self.settings_tabs.addTab(self.options_scroll, "导出设置")
        self.body_splitter.addWidget(self.settings_tabs)
        self.body_splitter.setChildrenCollapsible(False)
        self.body_splitter.setStretchFactor(0, 1)
        self.body_splitter.setSizes([700, 360])
        self.body_splitter.splitterMoved.connect(self._refresh_big_preview)
        layout.addWidget(self.body_splitter, 1)

        # 样式卡片
        self.cards_row = QHBoxLayout()
        self.cards_row.setSpacing(7)
        self.card_group = QButtonGroup(self)
        self.card_group.setExclusive(True)
        self.cards: Dict[str, _StyleCard] = {}
        self.options_layout.addLayout(self.cards_row)

        # 大图预览
        self.preview_header = QHBoxLayout()
        preview_header = self.preview_header
        self.preview_title = QLabel("预览")
        self.preview_title.setStyleSheet(f"font-size: 12px; font-weight: 600; color: {theme.TEXT_1};")
        preview_header.addWidget(self.preview_title)
        preview_header.addStretch(1)
        self.fit_toggle = QPushButton("100% 像素")
        self.fit_toggle.setFixedHeight(24)
        theme.style_push_button(self.fit_toggle, "secondary")
        self.fit_toggle.setCursor(Qt.PointingHandCursor)
        self.fit_toggle.clicked.connect(self._toggle_fit)
        preview_header.addWidget(self.fit_toggle)
        self.preview_host_layout.addLayout(preview_header)

        self.preview_scroll = QScrollArea(self)
        self.preview_scroll.setWidgetResizable(True)
        self.preview_scroll.setMinimumHeight(240)
        self.preview_scroll.setStyleSheet(
            f"QScrollArea {{ background-color: {theme.BG_1}; border: 1px solid {theme.BORDER_HEX}; border-radius: 8px; }}"
        )
        self.preview_label = OrientationPreviewLabel("正在生成预览…")
        self.preview_label.setAlignment(Qt.AlignCenter)
        self.preview_label.orientationMoved.connect(self._on_orientation_dragged)
        self.preview_label.orientationDragFinished.connect(self._on_orientation_drag_finished)
        self.preview_label.colorbarMoved.connect(self._on_colorbar_dragged)
        self.preview_label.colorbarDragFinished.connect(self._on_colorbar_drag_finished)
        self.preview_label.annotationMoved.connect(self._on_annotation_dragged)
        self.preview_label.annotationDragFinished.connect(self._on_annotation_drag_finished)
        self.preview_label.setToolTip(
            "可直接拖动图标题、轴标题、色条和三轴方向标；松开后更新完整预览。\n"
            "恢复该样式默认值可回到全部自动位置。"
        )
        self.preview_label.setStyleSheet(f"color: {theme.TEXT_2}; background: transparent;")
        self.preview_scroll.setWidget(self.preview_label)
        self.curve_editor = CurveStyleEditor(self.settings, self)
        self.combo_curve_range = self.curve_editor.range_mode
        self.options_layout.addWidget(self.curve_editor.range_panel)
        self.curve_editor.range_panel.hide()
        self.curve_editor.changed.connect(self._on_presentation_changed)
        self.curve_editor.validityChanged.connect(self._on_editor_validity)
        self.curve_editor.presetRequested.connect(self._apply_1d_preset)
        self.curve_editor.externalRestored.connect(self._restore_1d_external)
        self.curve_editor.resetAllRequested.connect(self._reset_1d_external)
        self.curve_editor.legacy_overrides = lambda: self._draft_overrides
        self.settings_tabs.addTab(self.curve_editor, "曲线与排版")
        self.preview_host_layout.addWidget(self.preview_scroll, 1)

        self.status_label = QLabel("")
        self._preview_status_active = False
        self.status_label.setWordWrap(True)
        self.status_label.setStyleSheet(f"color: {theme.TEXT_2}; font-size: 11px;")
        self.preview_host_layout.addWidget(self.status_label)

        # 微调
        self.tune_toggle = QPushButton("微调（选中样式） ▾")
        self.tune_toggle.setCheckable(True)
        self.tune_toggle.setFixedHeight(26)
        theme.style_push_button(self.tune_toggle, "secondary")
        self.tune_toggle.setCursor(Qt.PointingHandCursor)
        self.tune_toggle.toggled.connect(self._toggle_tune_panel)
        layout.addWidget(self.tune_toggle)

        self.tune_panel = QFrame(self)
        self.tune_panel.setStyleSheet(
            f"QFrame {{ background-color: {theme.BG_2}; border: 1px solid {theme.BORDER_HEX}; border-radius: 8px; }}"
        )
        tune_layout = QVBoxLayout(self.tune_panel)
        tune_layout.setContentsMargins(10, 8, 10, 8)
        tune_layout.setSpacing(6)

        # 色条行
        self.cbar_row = QHBoxLayout()
        self.chk_cbar = QCheckBox("显示色条")
        self.chk_cbar.setChecked(True)
        self.combo_cbar_pos = QComboBox()
        self.combo_cbar_pos.addItems(["右侧", "左侧", "顶部", "底部"])
        self.combo_cbar_tick = QComboBox()
        self.combo_cbar_tick.addItems(["真实数值", "仅端点", "Min/Max", "无文字"])
        self.spin_cbar_nticks = QSpinBox()
        self.spin_cbar_nticks.setRange(2, 8)
        self.spin_cbar_nticks.setValue(3)
        self.spin_cbar_len = _WheelSpinBox()
        self.spin_cbar_len.setRange(30, 100)
        self.spin_cbar_len.setValue(100)
        self.spin_cbar_len.setSuffix(" %")
        self.spin_cbar_len.setFixedWidth(84)
        self.spin_cbar_len.setToolTip(
            "色带沿长轴的长度（100% 为占满可用空间）；可直接输入或用鼠标滚轮调节"
        )
        self.chk_cbar_outline = QCheckBox("色条轮廓")
        for w, text in (
            (self.chk_cbar, ""), (QLabel("位置"), None), (self.combo_cbar_pos, None),
            (QLabel("刻度"), None), (self.combo_cbar_tick, None),
            (QLabel("数量"), None), (self.spin_cbar_nticks, None),
            (QLabel("长度"), None), (self.spin_cbar_len, None),
            (self.chk_cbar_outline, ""),
        ):
            self.cbar_row.addWidget(w)
        self.cbar_row.addStretch(1)
        tune_layout.addLayout(self.cbar_row)

        # 色条行 2：厚度与中心位置
        self.cbar_row2 = QHBoxLayout()
        self.spin_cbar_thick = _WheelDoubleSpinBox()
        self.spin_cbar_thick.setRange(0.5, 10.0)
        self.spin_cbar_thick.setSingleStep(0.1)
        self.spin_cbar_thick.setDecimals(1)
        self.spin_cbar_thick.setValue(2.2)
        self.spin_cbar_thick.setSuffix(" mm")
        self.spin_cbar_thick.setFixedWidth(84)
        self.spin_cbar_thick.setToolTip("色带厚度；可直接输入或用鼠标滚轮调节")
        self.spin_cbar_cx = _WheelDoubleSpinBox()
        self.spin_cbar_cx.setRange(0, 100)
        self.spin_cbar_cx.setValue(50)
        self.spin_cbar_cx.setSuffix(" %")
        self.spin_cbar_cx.setDecimals(2)
        self.spin_cbar_cx.setSingleStep(0.5)
        self.spin_cbar_cx.setFixedWidth(100)
        self.spin_cbar_cx.setToolTip(
            "色带中心在画布横向的位置（初始为自动居中值）；可直接输入或用鼠标滚轮调节"
        )
        self.spin_cbar_cy = _WheelDoubleSpinBox()
        self.spin_cbar_cy.setRange(0, 100)
        self.spin_cbar_cy.setValue(50)
        self.spin_cbar_cy.setSuffix(" %")
        self.spin_cbar_cy.setDecimals(2)
        self.spin_cbar_cy.setSingleStep(0.5)
        self.spin_cbar_cy.setFixedWidth(100)
        self.spin_cbar_cy.setToolTip(
            "色带中心在画布纵向的位置（初始为自动居中值）；可直接输入或用鼠标滚轮调节"
        )
        for w in (
            QLabel("厚度"), self.spin_cbar_thick,
            QLabel("中心 X"), self.spin_cbar_cx,
            QLabel("中心 Y"), self.spin_cbar_cy,
        ):
            self.cbar_row2.addWidget(w)
        self.cbar_row2.addStretch(1)
        tune_layout.addLayout(self.cbar_row2)

        # 边框行
        self.frame_row = QHBoxLayout()
        self.combo_frame = QComboBox()
        self.combo_frame.addItems(["四边框线", "开放轴线"])
        self.chk_box = QCheckBox("完整包围盒")
        self.chk_grid = QCheckBox("背部网格")
        self.frame_row.addWidget(QLabel("坐标边框"))
        self.frame_row.addWidget(self.combo_frame)
        self.frame_row.addWidget(self.chk_box)
        self.frame_row.addWidget(self.chk_grid)
        self.label_body_size = QLabel("数据体大小")
        self.spin_body_size = _WheelSpinBox()
        self.spin_body_size.setRange(0, 250)
        self.spin_body_size.setValue(100)
        self.spin_body_size.setSuffix(" %")
        self.spin_body_size.setFixedWidth(84)
        self.spin_body_size.setToolTip(
            "数据体在画面中的大小（100% 为充满内容区，超过 100% 可向页边扩展，"
            "最大 250%）；可直接输入或用鼠标滚轮调节"
        )
        self.frame_row.addSpacing(12)
        self.frame_row.addWidget(self.label_body_size)
        self.frame_row.addWidget(self.spin_body_size)
        self.frame_row.addSpacing(12)
        self.frame_row.addWidget(QLabel("面板编号"))
        self.edit_panel_label = QLineEdit()
        self.edit_panel_label.setMaxLength(8)
        self.edit_panel_label.setFixedWidth(64)
        self.edit_panel_label.setPlaceholderText("如 a")
        self.frame_row.addWidget(self.edit_panel_label)
        self.frame_row.addStretch(1)
        tune_layout.addLayout(self.frame_row)

        self.orientation_row = QWidget()
        orientation_layout = QHBoxLayout(self.orientation_row)
        orientation_layout.setContentsMargins(0, 0, 0, 0)
        self.chk_orientation = QCheckBox("三轴方向标")
        orientation_layout.addWidget(self.chk_orientation)
        self.spin_orientation_cx = _WheelDoubleSpinBox()
        self.spin_orientation_cy = _WheelDoubleSpinBox()
        for box, label in ((self.spin_orientation_cx, "中心 X"),
                           (self.spin_orientation_cy, "中心 Y")):
            box.setRange(0., 100.)
            box.setDecimals(2)
            box.setSingleStep(0.5)
            box.setSuffix(" %")
            box.setFixedWidth(100)
            orientation_layout.addWidget(QLabel(label))
            orientation_layout.addWidget(box)
        self.btn_orientation_auto = QPushButton("自动位置")
        self.btn_orientation_auto.setFixedHeight(24)
        theme.style_push_button(self.btn_orientation_auto, "secondary")
        orientation_layout.addWidget(self.btn_orientation_auto)
        orientation_layout.addStretch(1)
        tune_layout.addWidget(self.orientation_row)

        self.axis_ticks_row = QHBoxLayout()
        self.axis_ticks_row.addWidget(QLabel("坐标轴刻度"))
        self.axis_ticks_row.addWidget(QLabel("数量"))
        self.spin_axis_nticks = QSpinBox()
        self.spin_axis_nticks.setRange(2, 8)
        self.spin_axis_nticks.setValue(5)
        self.spin_axis_nticks.setToolTip(
            "坐标轴主刻度的目标数量；自动选取好读数值，实际数量可能略有调整。\n"
            "1D 在“坐标”页单独设置的横轴或纵轴数量优先。"
        )
        self.axis_ticks_row.addWidget(self.spin_axis_nticks)
        self.axis_ticks_row.addStretch(1)
        tune_layout.addLayout(self.axis_ticks_row)

        self.tick_row = QWidget()
        tick_layout = QHBoxLayout(self.tick_row)
        tick_layout.setContentsMargins(0, 0, 0, 0)
        tick_layout.addWidget(QLabel("刻线方向"))
        self.combo_tick_direction = QComboBox()
        self.combo_tick_direction.addItem("朝内", "in")
        self.combo_tick_direction.addItem("朝外", "out")
        tick_layout.addWidget(self.combo_tick_direction)
        tick_layout.addSpacing(12)
        tick_layout.addWidget(QLabel("刻线颜色"))
        self.combo_tick_color = QComboBox()
        self.combo_tick_color.addItem("黑色", "#000000")
        self.combo_tick_color.addItem("白色", "#ffffff")
        self.combo_tick_color.setToolTip("仅改变坐标轴刻线颜色，刻度数字和轴名保持原样")
        tick_layout.addWidget(self.combo_tick_color)
        tick_layout.addStretch(1)
        tune_layout.addWidget(self.tick_row)

        # 轴标签行：用户命名各轴名（四个视图族通用；2D/1D 横+纵两条，
        # 3D 是 X / Y / E 三条，与快照 axis_titles 的绘制顺序一致）
        self.axis_row = QHBoxLayout()
        self.axis_row.addWidget(QLabel("轴标签"))
        self.axis_prefixes = []
        self.axis_edits = []
        for hint in ("横轴", "纵轴", "E"):
            prefix = QLabel(hint)
            prefix.setMinimumWidth(32)
            edit = QLineEdit()
            edit.setMaxLength(40)
            edit.setMinimumWidth(140)
            edit.setPlaceholderText("留空则不显示")
            edit.setToolTip(
                "图片上的坐标轴名称：打开面板时带入当前自动标签，可直接改成自己的轴名；\n"
                "清空则该轴不显示标签，「自动」按钮恢复全部自动标签。"
            )
            self.axis_prefixes.append(prefix)
            self.axis_edits.append(edit)
            self.axis_row.addWidget(prefix)
            self.axis_row.addWidget(edit)
        (
            self.label_axis_x, self.label_axis_y, self.label_axis_z,
        ) = self.axis_prefixes
        (
            self.edit_axis_x, self.edit_axis_y, self.edit_axis_z,
        ) = self.axis_edits
        self.btn_axis_auto = QPushButton("自动")
        self.btn_axis_auto.setFixedHeight(24)
        theme.style_push_button(self.btn_axis_auto, "secondary")
        self.btn_axis_auto.setCursor(Qt.PointingHandCursor)
        self.btn_axis_auto.setToolTip("把所有轴名恢复为当前结果的自动标签")
        self.axis_row.addWidget(self.btn_axis_auto)
        self.axis_row.addStretch(1)
        tune_layout.addLayout(self.axis_row)

        # 标题行：用户命名 + 位置/对齐/距离（四个视图族通用）
        self.title_row = QHBoxLayout()
        self.chk_title = QCheckBox("显示标题")
        self.chk_title.setChecked(True)
        self.edit_title = QLineEdit()
        self.edit_title.setMaxLength(120)
        self.edit_title.setMinimumWidth(240)
        self.edit_title.setPlaceholderText("留空则不显示标题")
        self.edit_title.setToolTip(
            "图片上的标题文字：打开面板时带入当前自动标题，可直接改成自己的图题；\n"
            "清空则不显示标题，「自动」按钮恢复为自动标题。"
        )
        self.btn_title_auto = QPushButton("自动")
        self.btn_title_auto.setFixedHeight(24)
        theme.style_push_button(self.btn_title_auto, "secondary")
        self.btn_title_auto.setCursor(Qt.PointingHandCursor)
        self.btn_title_auto.setToolTip("把标题恢复为当前结果自动标题")
        self.combo_title_pos = QComboBox()
        self.combo_title_pos.addItems(["顶部", "底部"])
        self.combo_title_align = QComboBox()
        self.combo_title_align.addItems(["左", "居中", "右"])
        self.spin_title_gap = _WheelDoubleSpinBox()
        self.spin_title_gap.setRange(0.0, 20.0)
        self.spin_title_gap.setSingleStep(0.5)
        self.spin_title_gap.setDecimals(1)
        self.spin_title_gap.setValue(TITLE_GAP_DEFAULT_MM)
        self.spin_title_gap.setSuffix(" mm")
        self.spin_title_gap.setFixedWidth(84)
        self.spin_title_gap.setToolTip(
            "标题与坐标框之间的距离（含刻度、轴名、图例，或顶/底色条）；\n"
            "可直接输入或用鼠标滚轮调节"
        )
        for widget in (
            self.chk_title, self.edit_title, self.btn_title_auto,
            QLabel("位置"), self.combo_title_pos,
            QLabel("对齐"), self.combo_title_align,
            QLabel("距离"), self.spin_title_gap,
        ):
            self.title_row.addWidget(widget)
        self.title_row.addStretch(1)
        tune_layout.addLayout(self.title_row)

        font_row = QHBoxLayout()
        self.font_row = font_row
        self.combo_font_english = QComboBox()
        self.combo_font_chinese = QComboBox()
        from matplotlib.font_manager import fontManager
        installed = {font.name for font in fontManager.ttflist}
        for label, combo, choices in (
            ("英文字体", self.combo_font_english, ENGLISH_FONTS),
            ("中文字体", self.combo_font_chinese, CHINESE_FONTS),
        ):
            font_row.addWidget(QLabel(label))
            for name, family in choices:
                combo.addItem(name if family in installed else name + "（未安装）", family)
            combo.setToolTip("用于标题、轴名、刻度和图例；未安装的字体自动回退。")
            font_row.addWidget(combo)
        font_row.addStretch(1)
        tune_layout.addLayout(font_row)

        reset_row = QHBoxLayout()
        self.btn_reset_style = QPushButton("恢复该样式默认值")
        self.btn_reset_style.setFixedHeight(26)
        theme.style_push_button(self.btn_reset_style, "secondary")
        self.btn_reset_style.setCursor(Qt.PointingHandCursor)
        self.btn_reset_style.clicked.connect(self._reset_style_overrides)
        reset_row.addWidget(self.btn_reset_style)
        reset_row.addStretch(1)
        tune_layout.addLayout(reset_row)
        self.tune_panel.setVisible(False)
        layout.addWidget(self.tune_panel)

        # 输出
        output_title = QLabel("输出设置", self.options_container)
        output_title.setStyleSheet(f"color: {theme.TEXT_1}; font-size: 11px; font-weight: 600;")
        self.options_layout.addWidget(output_title)
        self.output_frame = QFrame(self.options_container)
        output_frame = self.output_frame
        output_frame.setStyleSheet("QFrame { background: transparent; border: none; }")
        output_grid = QGridLayout(output_frame)
        output_grid.setContentsMargins(0, 0, 0, 0)
        output_grid.setHorizontalSpacing(12)
        output_grid.setVerticalSpacing(10)

        def paired(first, second):
            host = QWidget(output_frame)
            row = QHBoxLayout(host)
            row.setContentsMargins(0, 0, 0, 0)
            row.setSpacing(7)
            row.addWidget(first, 1)
            row.addWidget(second, 1)
            return host

        self.combo_width = ChevronComboBox()
        self.combo_width.addItems(["89 mm（单栏）", "183 mm（双栏）", "自定义"])
        self.spin_width = QDoubleSpinBox()
        self.spin_width.setRange(20.0, 300.0)
        self.spin_width.setSuffix(" mm")
        self.spin_width.setValue(89.0)
        self.spin_width.setVisible(False)
        output_grid.addWidget(QLabel("宽度"), 0, 0)
        output_grid.addWidget(paired(self.combo_width, self.spin_width), 0, 1)
        self.spin_height = QDoubleSpinBox()
        self.spin_height.setRange(20.0, 300.0)
        self.spin_height.setSuffix(" mm")
        output_grid.addWidget(QLabel("高度"), 1, 0)
        output_grid.addWidget(self.spin_height, 1, 1)
        self.auto_height_label = QLabel("自动计算中…")
        self.auto_height_label.setToolTip("根据当前绘图区比例、图例和坐标文字计算图片高度")
        self.auto_height_label.hide()
        output_grid.addWidget(self.auto_height_label, 1, 1)
        self.combo_dpi = ChevronComboBox()
        self.combo_dpi.addItems(["300", "600", "自定义"])
        self.spin_dpi = QSpinBox()
        self.spin_dpi.setRange(72, 2400)
        self.spin_dpi.setValue(600)
        self.spin_dpi.setVisible(False)
        output_grid.addWidget(QLabel("分辨率"), 2, 0)
        output_grid.addWidget(paired(self.combo_dpi, self.spin_dpi), 2, 1)
        self.combo_format = ChevronComboBox()
        output_grid.addWidget(QLabel("格式"), 3, 0)
        output_grid.addWidget(self.combo_format, 3, 1)
        self.chk_transparent = QCheckBox("透明背景")
        self.chk_transparent.setToolTip(
            "导出时不填充白底：PNG 带 alpha 通道，PDF/SVG 页面底色留空。\n"
            "预览以棋盘格标示透明区域，导出的文件本身不含棋盘格。"
        )
        output_grid.addWidget(QLabel("背景"), 4, 0)
        output_grid.addWidget(self.chk_transparent, 4, 1)
        self.combo_language = ChevronComboBox()
        self.combo_language.setObjectName("publicationLanguage")
        self.combo_language.setProperty("i18nSkip", True)
        for code, name in LANGUAGES.items():
            self.combo_language.addItem(name, code)
        self.combo_language.setCurrentIndex(self.combo_language.findData(resolve_language()))
        language_label = QLabel("本图语言")
        language_label.setBuddy(self.combo_language)
        language_label.setToolTip("仅更改当前图的自动标注语言，保留自定义文字。")
        output_grid.addWidget(language_label, 5, 0)
        output_grid.addWidget(self.combo_language, 5, 1)
        self.options_layout.addWidget(output_frame)
        self.options_layout.addStretch(1)

        # 底部按钮
        footer = QHBoxLayout()
        self.btn_update = QPushButton("更新预览")
        self.btn_export = QPushButton("导出此预览")
        self.btn_cancel = QPushButton("取消")
        theme.set_button_icon(self.btn_update, "ic_fluent_arrow_reset_regular", 15)
        self.btn_update.setIconSize(QSize(15, 15))
        theme.set_button_icon(
            self.btn_export, "ic_fluent_arrow_export_regular", 15, on_accent=True
        )
        self.btn_export.setIconSize(QSize(15, 15))
        for btn, kind in (
            (self.btn_update, "secondary"),
            (self.btn_export, "primary"),
            (self.btn_cancel, "secondary"),
        ):
            btn.setFixedHeight(30)
            theme.style_push_button(btn, kind)
            btn.setCursor(Qt.PointingHandCursor)
        self.btn_update.clicked.connect(self._on_update_preview)
        self.btn_export.clicked.connect(self._on_export)
        self.btn_cancel.clicked.connect(self.reject)
        footer.addWidget(self.btn_update)
        self.chk_view_recipe = QCheckBox("同时保存复现文件")
        self.chk_view_recipe.setToolTip("保存原始 NPZ 路径、有效处理链、显示参数与出版设置，可再次加载。")
        self.chk_view_recipe.setChecked(bool(self._host_state.save_view_recipe))
        self.chk_view_recipe.toggled.connect(
            lambda enabled: setattr(self._host_state, "save_view_recipe", bool(enabled)))
        footer.addWidget(self.chk_view_recipe)
        footer.addStretch(1)
        footer.addWidget(self.btn_export)
        footer.addWidget(self.btn_cancel)
        layout.addLayout(footer)

        # 微调信号
        self.chk_cbar.toggled.connect(self._on_tune_changed)
        self.combo_cbar_pos.currentIndexChanged.connect(self._on_cbar_position_changed)
        self.combo_cbar_tick.currentIndexChanged.connect(self._on_tune_changed)
        self.spin_cbar_nticks.valueChanged.connect(self._on_tune_changed)
        self.spin_cbar_len.valueChanged.connect(self._on_tune_changed)
        self.chk_cbar_outline.toggled.connect(self._on_tune_changed)
        self.spin_cbar_thick.valueChanged.connect(self._on_tune_changed)
        self.spin_cbar_cx.valueChanged.connect(self._on_center_changed)
        self.spin_cbar_cy.valueChanged.connect(self._on_center_changed)
        self.combo_frame.currentIndexChanged.connect(self._on_tune_changed)
        self.spin_axis_nticks.valueChanged.connect(self._on_tune_changed)
        self.combo_tick_direction.currentIndexChanged.connect(self._on_tune_changed)
        self.combo_tick_color.currentIndexChanged.connect(self._on_tune_changed)
        self.chk_box.toggled.connect(self._on_tune_changed)
        self.chk_grid.toggled.connect(self._on_tune_changed)
        self.chk_orientation.toggled.connect(self._on_tune_changed)
        self.spin_orientation_cx.valueChanged.connect(self._on_orientation_position_changed)
        self.spin_orientation_cy.valueChanged.connect(self._on_orientation_position_changed)
        self.btn_orientation_auto.clicked.connect(self._on_orientation_auto)
        self.chk_title.toggled.connect(self._on_tune_changed)
        self.edit_title.textChanged.connect(self._on_tune_changed)
        self.btn_title_auto.clicked.connect(self._on_title_auto)
        self.combo_title_pos.currentIndexChanged.connect(self._on_title_layout_changed)
        self.combo_title_align.currentIndexChanged.connect(self._on_title_layout_changed)
        self.spin_title_gap.valueChanged.connect(self._on_title_layout_changed)
        self.combo_font_english.currentIndexChanged.connect(self._on_tune_changed)
        self.combo_font_chinese.currentIndexChanged.connect(self._on_tune_changed)
        self.edit_panel_label.textChanged.connect(self._on_tune_changed)
        self.spin_body_size.valueChanged.connect(self._on_tune_changed)
        for edit in self.axis_edits:
            edit.textChanged.connect(self._on_tune_changed)
        self.btn_axis_auto.clicked.connect(self._on_axis_auto)

        # 输出信号
        self.combo_width.currentIndexChanged.connect(self._on_output_changed)
        self.spin_width.valueChanged.connect(self._on_output_changed)
        self.spin_height.valueChanged.connect(self._on_output_changed)
        self.combo_dpi.currentIndexChanged.connect(self._on_output_changed)
        self.spin_dpi.valueChanged.connect(self._on_output_changed)
        self.combo_format.currentIndexChanged.connect(self._on_output_changed)
        self.combo_language.currentIndexChanged.connect(self._on_language_changed)
        self.chk_transparent.toggled.connect(self._on_output_changed)
        self.curve_editor.configure_common([
            ("显示标题", self.chk_title, self.title_row),
            ("标题文字", self.edit_title, self.title_row),
            ("自动标题", self.btn_title_auto, self.title_row),
            ("标题位置", self.combo_title_pos, self.title_row),
            ("标题对齐", self.combo_title_align, self.title_row),
            ("标题距离", self.spin_title_gap, self.title_row),
            ("横轴名称", self.edit_axis_x, self.axis_row),
            ("纵轴名称", self.edit_axis_y, self.axis_row),
            ("自动轴名", self.btn_axis_auto, self.axis_row),
            ("英文字体", self.combo_font_english, self.font_row),
            ("中文字体", self.combo_font_chinese, self.font_row),
            ("面板编号", self.edit_panel_label, self.frame_row),
            ("坐标边框", self.combo_frame, self.frame_row),
        ])
        for widget, padding in ((self.btn_update, 24), (self.btn_export, 24)):
            widget.setMinimumWidth(widget.fontMetrics().horizontalAdvance(widget.text()) + padding)
            widget.updateGeometry()
        self._sync_export_button()

    def _sync_export_button(self):
        self.btn_export.setEnabled(
            self.snapshot is not None and self._big_ready and self._editor_valid
        )

    # ------------------------------------------------------------- 打开/快照

    def open_for_current_view(self) -> bool:
        """捕获当前视图快照并打开面板。失败时提示并返回 False。"""
        # PyQt5 中未捕获的槽函数异常会 qFatal 终止进程：此处兜底一切异常。
        try:
            snapshot = self._capture_snapshot()
        except ExportError as exc:
            self.show_message("无法导出图片", str(exc))
            return False
        except Exception as exc:  # noqa: BLE001
            self.show_message(
                "无法导出图片", f"{type(exc).__name__}: {exc}"
            )
            return False
        try:
            self._adopt_snapshot(snapshot)
        except Exception as exc:  # noqa: BLE001
            self.show_message(
                "无法生成预览", f"{type(exc).__name__}: {exc}"
            )
            return False
        self.show()
        self.raise_()
        self.activateWindow()
        return True

    def _clear_big_preview(self, text):
        self._big_ready = False
        self._big_pixmap = None
        self._curve_height_mm = None
        self.preview_label.clear_orientation()
        self.preview_label.clear_colorbar()
        for name in DRAGGABLE_TEXT_IDS:
            self.preview_label.clear_annotation(name)
        self.preview_label.setText(text)
        self.preview_label.adjustSize()
        self._sync_export_button()

    def _adopt_snapshot(self, snapshot):
        self._remember_page()
        self._debounce.stop()
        self.snapshot = snapshot
        self._preview_cache.clear()
        self._orientation_previews.clear()
        self._clear_big_preview("正在生成预览…")
        family = snapshot.view_family
        self._editor_valid = True

        style, committed = committed_style_for(self.settings, family)
        self._committed_overrides = {
            s.style_id: committed if s.style_id == style.style_id else self._load_committed(s.style_id)
            for s in styles_for_family(family)
        }
        self._draft_style_id = style.style_id
        self._draft_overrides = dict(self._committed_overrides.get(style.style_id, {}))
        restored = self._restored_publication_for(snapshot.source_page_id)
        self._restored_style_params = {}
        remembered = None
        if family == "1d":
            remembered = self.session.pages.get(snapshot.source_page_id)
            if remembered is not None:
                self.presentation = remembered["presentation"].clone()
                self._page_style_drafts = copy.deepcopy(remembered["drafts"])
                self._draft_style_id = remembered["style_id"]
                self._draft_overrides = dict(self._page_style_drafts.get(self._draft_style_id, {}))
            else:
                self.presentation = load_presentation(self.settings, style.style_id)
                self._page_style_drafts = copy.deepcopy(self._committed_overrides)
            if self.width() < 1120:
                self.resize(1120, 820)
        if restored.get("style_id") in self._committed_overrides:
            self._restored_style_params = {restored["style_id"]: copy.deepcopy(restored["style_params"])}
            if remembered is None:
                self._draft_style_id = restored["style_id"]
                self._draft_overrides = copy.deepcopy(restored["overrides"])
                if family == "1d":
                    self.presentation = Figure1DPresentation.from_dict(restored.get("presentation"))
                    self._page_style_drafts[self._draft_style_id] = copy.deepcopy(self._draft_overrides)
        if family == "1d":
            self.curve_editor.set_snapshot(snapshot, self.presentation, self._current_style())
        else:
            draft = self._image_drafts.get(snapshot.source_page_id)
            if draft and draft[0] in self._committed_overrides:
                self._draft_style_id, self._draft_overrides = draft[0], dict(draft[1])
        is_curve = family == "1d"
        self.curve_editor.range_panel.setVisible(is_curve)
        self.settings_tabs.setCurrentIndex(0)
        self.settings_tabs.setTabVisible(1, is_curve)
        self.settings_tabs.tabBar().setVisible(is_curve)
        self.settings_tabs.setMinimumWidth(420 if is_curve else 330)
        self.settings_tabs.setMaximumWidth(560 if is_curve else 390)
        self.curve_editor.show_common(family == "1d")
        self.tune_toggle.setVisible(family != "1d")
        if family == "1d":
            self.tune_panel.hide()

        self._rebuild_cards()
        self._load_output_options_ui()
        self._sync_tune_ui_from_draft()
        self._sync_export_button()
        self._regenerate_previews()
        QTimer.singleShot(0, self._refresh_big_preview)

    def _load_committed(self, style_id: str) -> Dict[str, Any]:
        from bandscope.exporting.publication_models import load_overrides

        return load_overrides(self.settings, self.snapshot.view_family, style_id)

    def _rebuild_cards(self):
        for card in self.cards.values():
            self.card_group.removeButton(card)
            card.setParent(None)
            card.deleteLater()
        self.cards = {}
        while self.cards_row.count():
            item = self.cards_row.takeAt(0)
            if item.widget() is not None:
                item.widget().deleteLater()
        for style in styles_for_family(self.snapshot.view_family):
            card = _StyleCard(style, self)
            card.set_tuned(bool(self._committed_overrides.get(style.style_id)))
            card.clicked.connect(lambda _=False, sid=style.style_id: self._on_card_clicked(sid))
            self.card_group.addButton(card)
            self.cards[style.style_id] = card
            self.cards_row.addWidget(card)
        self.cards_row.addStretch(1)
        self.cards[self._draft_style_id].setChecked(True)
        self._update_tune_availability()

    # ------------------------------------------------------------- 微调草稿

    def _update_tune_availability(self):
        family = self.snapshot.view_family
        has_cbar = family in ("2d", "3d")
        self.tick_row.setVisible(family == "2d")
        for row in (self.cbar_row, self.cbar_row2):
            for i in range(row.count()):
                w = row.itemAt(i).widget()
                if w is not None:
                    w.setEnabled(has_cbar)
        self.combo_frame.setVisible(family in ("1d", "2d"))
        self.frame_row.itemAt(0).widget().setVisible(family in ("1d", "2d"))
        self.chk_box.setVisible(family == "3d")
        self.chk_grid.setVisible(family == "3d")
        self.chk_orientation.setVisible(family == "3d")
        self.orientation_row.setVisible(family == "3d")
        self.label_body_size.setVisible(family == "3d")
        self.spin_body_size.setVisible(family == "3d")
        # 轴标签行：3D 是 X / Y / E 三条轴名，其余是横轴 / 纵轴两条
        is_3d = family == "3d"
        for prefix, hint in zip(
            self.axis_prefixes, ("X", "Y", "E") if is_3d else ("横轴", "纵轴", "")
        ):
            prefix.setText(hint)
        for widget in (self.label_axis_z, self.edit_axis_z):
            widget.setVisible(is_3d)
        # 标题行（命名/位置/对齐/距离）对四个视图族都可用，无可见性切换

    def _sync_tune_ui_from_draft(self):
        ov = self._draft_overrides
        style = self._current_style()
        params = style.params
        blockers = [
            (self.chk_cbar,), (self.combo_cbar_pos,), (self.combo_cbar_tick,),
            (self.spin_cbar_nticks,), (self.spin_cbar_len,), (self.chk_cbar_outline,),
            (self.combo_frame,), (self.spin_axis_nticks,),
            (self.combo_tick_direction,), (self.combo_tick_color,),
            (self.chk_box,), (self.chk_grid,), (self.chk_title,), (self.edit_panel_label,),
            (self.chk_orientation,),
            (self.spin_orientation_cx,), (self.spin_orientation_cy,),
            (self.edit_axis_x,), (self.edit_axis_y,), (self.edit_axis_z,),
            (self.edit_title,), (self.combo_title_pos,), (self.combo_title_align,),
            (self.spin_title_gap,),
            (self.combo_font_english,), (self.combo_font_chinese,),
            (self.spin_body_size,),
            (self.spin_cbar_thick,), (self.spin_cbar_cx,), (self.spin_cbar_cy,),
        ]
        for (w,) in blockers:
            w.blockSignals(True)
        try:
            for key, combo in (
                ("font_english", self.combo_font_english),
                ("font_chinese", self.combo_font_chinese),
            ):
                index = combo.findData(ov.get(key, FONT_DEFAULTS[key]))
                combo.setCurrentIndex(max(0, index))
            self.chk_cbar.setChecked(bool(ov.get("colorbar_visible", True)))
            pos = ov.get("colorbar_position", params.get("colorbar_position", "right"))
            self.combo_cbar_pos.setCurrentIndex(
                {"right": 0, "left": 1, "top": 2, "bottom": 3}.get(pos, 0)
            )
            mode = ov.get("colorbar_tick_mode", "values")
            self.combo_cbar_tick.setCurrentIndex(
                {"values": 0, "endpoints": 1, "lowhigh": 2, "none": 3}.get(mode, 0)
            )
            self.spin_cbar_nticks.setValue(
                int(ov.get("colorbar_nticks", params.get("colorbar_ticks", 3)))
            )
            self.chk_cbar_outline.setChecked(
                bool(ov.get("colorbar_outline", params.get("colorbar_outline", False)))
            )
            self.spin_cbar_len.setValue(int(ov.get("colorbar_length", 100)))
            self.spin_cbar_thick.setValue(float(ov.get(
                "colorbar_thickness", params.get("colorbar_thickness_mm", 2.2)
            )))
            # 中心位置：覆盖优先；否则以当前布局下色带的默认中心为初始值
            self._center_dirty = "colorbar_cx" in ov or "colorbar_cy" in ov
            center = self._compute_cbar_default_center(ov)
            if center is not None:
                self.spin_cbar_cx.setValue(
                    round(float(ov.get("colorbar_cx", center[0])), 2)
                )
                self.spin_cbar_cy.setValue(
                    round(float(ov.get("colorbar_cy", center[1])), 2)
                )
            default_axis_ticks = params.get(
                "max_major_ticks", 3 if self.snapshot.view_family == "3d" else 5
            )
            self.spin_axis_nticks.setValue(int(ov.get("axis_nticks", default_axis_ticks)))
            frame = ov.get("frame_mode", params.get("frame_mode", "open"))
            self.combo_frame.setCurrentIndex(0 if frame == "box" else 1)
            for key, combo, default in (
                ("tick_direction", self.combo_tick_direction, params.get("tick_direction", "out")),
                ("tick_color", self.combo_tick_color, params.get("ink_color", "#000000")),
            ):
                combo.setCurrentIndex(max(0, combo.findData(ov.get(key, default))))
            self.chk_box.setChecked(bool(ov.get("show_box", params.get("show_box", False))))
            self.chk_grid.setChecked(bool(ov.get("show_grid", params.get("show_grid", False))))
            self.chk_orientation.setChecked(bool(ov.get("show_orientation", False)))
            self._orientation_position_dirty = any(
                key in ov for key in ("orientation_cx", "orientation_cy")
            )
            center = self._orientation_default_center(ov)
            for box, key, value in zip(
                (self.spin_orientation_cx, self.spin_orientation_cy),
                ("orientation_cx", "orientation_cy"), center,
            ):
                box.setValue(float(ov.get(key, value)))
            self.chk_title.setChecked(bool(ov.get("show_title", True)))
            # 有 title_text 覆盖就用它（可能是空串 = 明确不要标题）；否则带入自动标题
            self.edit_title.setText(
                str(ov["title_text"]) if "title_text" in ov else self._auto_title()
            )
            self.combo_title_pos.setCurrentIndex(
                0 if ov.get("title_position", "top") == "top" else 1
            )
            self.combo_title_align.setCurrentIndex(
                {"left": 0, "center": 1, "right": 2}.get(
                    ov.get("title_align", "center"), 1
                )
            )
            self.spin_title_gap.setValue(
                float(ov.get("title_gap_mm", TITLE_GAP_DEFAULT_MM))
            )
            self.edit_panel_label.setText(str(ov.get("panel_label", "")))
            # 轴标签：有覆盖就用它（可能是空串 = 明确不要该轴标签）；否则带入自动标签
            for edit, key, auto in zip(
                self.axis_edits, AXIS_LABEL_OVERRIDE_KEYS, self._auto_axis_labels()
            ):
                edit.setText(str(ov[key]) if key in ov else auto)
            self.spin_body_size.setValue(int(ov.get("body_size", 100)))
        finally:
            for (w,) in blockers:
                w.blockSignals(False)
        # 草稿重建（换快照/换样式/恢复默认）时清空各位置的几何记忆
        self._cbar_pos_memory.clear()
        self._cbar_pos_current = self._current_cbar_position()
        self._update_orientation_controls()

    def _collect_overrides_from_ui(self) -> Dict[str, Any]:
        family = self.snapshot.view_family
        ov: Dict[str, Any] = {}
        for key, combo in (
            ("font_english", self.combo_font_english),
            ("font_chinese", self.combo_font_chinese),
        ):
            if combo.currentData() != FONT_DEFAULTS[key]:
                ov[key] = combo.currentData()
        if family in ("2d", "3d"):
            if not self.chk_cbar.isChecked():
                ov["colorbar_visible"] = False
            pos = {0: "right", 1: "left", 2: "top", 3: "bottom"}[self.combo_cbar_pos.currentIndex()]
            default_pos = self._current_style().params.get("colorbar_position", "right")
            if pos != default_pos:
                ov["colorbar_position"] = pos
            mode = {0: "values", 1: "endpoints", 2: "lowhigh", 3: "none"}[self.combo_cbar_tick.currentIndex()]
            if mode != "values":
                ov["colorbar_tick_mode"] = mode
            nticks = int(self.spin_cbar_nticks.value())
            if nticks != int(self._current_style().params.get("colorbar_ticks", 3)):
                ov["colorbar_nticks"] = nticks
            outline = self.chk_cbar_outline.isChecked()
            if outline != bool(self._current_style().params.get("colorbar_outline", False)):
                ov["colorbar_outline"] = outline
            cbar_len = int(self.spin_cbar_len.value())
            if cbar_len != 100:
                ov["colorbar_length"] = cbar_len
            thick = float(self.spin_cbar_thick.value())
            default_thick = float(self._current_style().params.get("colorbar_thickness_mm", 2.2))
            if abs(thick - default_thick) > 1e-6:
                ov["colorbar_thickness"] = thick
            # 中心位置：与当前布局默认中心不同的轴才存为覆盖
            center = self._compute_cbar_default_center(ov)
            if center is not None and self._center_dirty:
                if abs(self.spin_cbar_cx.value() - round(center[0], 2)) > 0.004:
                    ov["colorbar_cx"] = float(self.spin_cbar_cx.value())
                if abs(self.spin_cbar_cy.value() - round(center[1], 2)) > 0.004:
                    ov["colorbar_cy"] = float(self.spin_cbar_cy.value())
        params = self._current_style().params
        default_axis_ticks = params.get("max_major_ticks", 3 if family == "3d" else 5)
        axis_nticks = int(self.spin_axis_nticks.value())
        if axis_nticks != int(default_axis_ticks):
            ov["axis_nticks"] = axis_nticks
        if family in ("1d", "2d"):
            frame = "box" if self.combo_frame.currentIndex() == 0 else "open"
            if frame != self._current_style().params.get("frame_mode", "open"):
                ov["frame_mode"] = frame
        if family == "2d":
            for key, combo, default in (
                ("tick_direction", self.combo_tick_direction, self._current_style().params.get("tick_direction", "out")),
                ("tick_color", self.combo_tick_color, self._current_style().params.get("ink_color", "#000000")),
            ):
                if combo.currentData() != default:
                    ov[key] = combo.currentData()
        if family == "3d":
            if self.chk_box.isChecked() != bool(self._current_style().params.get("show_box", False)):
                ov["show_box"] = self.chk_box.isChecked()
            if self.chk_grid.isChecked() != bool(self._current_style().params.get("show_grid", False)):
                ov["show_grid"] = self.chk_grid.isChecked()
            if self.chk_orientation.isChecked():
                ov["show_orientation"] = True
            if self._orientation_position_dirty:
                ov["orientation_cx"] = float(self.spin_orientation_cx.value())
                ov["orientation_cy"] = float(self.spin_orientation_cy.value())
            body_size = int(self.spin_body_size.value())
            if body_size != 100:
                ov["body_size"] = body_size
        # 标题：四个视图族通用；与自动标题一致时不写入覆盖，保持设置干净
        if not self.chk_title.isChecked():
            ov["show_title"] = False
        title = self.edit_title.text().strip()
        if title != self._auto_title().strip() or self._draft_overrides.get("title_text") == title:
            ov["title_text"] = title          # 可能是空串 = 用户明确不要标题
        if self.combo_title_pos.currentIndex() == 1:
            ov["title_position"] = "bottom"
        align = {0: "left", 1: "center", 2: "right"}[self.combo_title_align.currentIndex()]
        if align != "center":
            ov["title_align"] = align
        gap = float(self.spin_title_gap.value())
        if abs(gap - TITLE_GAP_DEFAULT_MM) > 1e-6:
            ov["title_gap_mm"] = gap
        panel = self.edit_panel_label.text().strip()
        if panel:
            ov["panel_label"] = panel
        # 轴标签：与自动标签一致时不写入覆盖，保持设置干净
        for edit, key, auto in zip(
            self.axis_edits, AXIS_LABEL_OVERRIDE_KEYS, self._auto_axis_labels()
        ):
            text = edit.text().strip()
            if text != auto.strip() or self._draft_overrides.get(key) == text:
                ov[key] = text          # 可能是空串 = 用户明确不要该轴标签
        for name in DRAGGABLE_TEXT_IDS:
            for key in (f"{name}_cx", f"{name}_cy"):
                if key in self._draft_overrides:
                    ov[key] = self._draft_overrides[key]
        return validate_overrides(family, ov)

    def _auto_title(self) -> str:
        """当前快照的自动标题（切片/积分/结果类型）；没有则为空串。"""
        snapshot = self.snapshot
        if snapshot is None:
            return ""
        return str(figure_snapshot(snapshot, self.combo_language.currentData()).payload.get("title") or "")

    def _on_title_auto(self, *_args):
        """「自动」按钮：把标题文本框恢复为当前自动标题（即撤销命名覆盖）。"""
        self._draft_overrides.pop("title_text", None)
        self.edit_title.setText(self._auto_title())
        self._on_tune_changed()

    def _on_title_layout_changed(self, *_args):
        self._draft_overrides.pop("title_cx", None)
        self._draft_overrides.pop("title_cy", None)
        self._on_tune_changed()

    def _auto_axis_labels(self) -> Tuple[str, str, str]:
        """当前快照的自动轴标签，按 xlabel / ylabel / zlabel 顺序补齐到三条。

        3D 的第三条是 E 轴（键名沿用 matplotlib 的 zlabel 习惯，与
        快照 axis_titles 的绘制顺序 X / Y / E 一一对应）。
        """
        if self.snapshot is None:
            return ("", "", "")
        labels = auto_axis_labels(figure_snapshot(self.snapshot, self.combo_language.currentData()))
        return tuple(labels) + ("",) * (3 - len(labels))

    def _on_axis_auto(self, *_args):
        """「自动」按钮：把三个轴名恢复为当前自动标签（撤销命名覆盖）。"""
        for edit, key, auto in zip(self.axis_edits, AXIS_LABEL_OVERRIDE_KEYS, self._auto_axis_labels()):
            self._draft_overrides.pop(key, None)
            with QSignalBlocker(edit):
                edit.setText(auto)
        self._on_tune_changed()

    def _current_style(self):
        from bandscope.exporting.publication_models import resolve_style

        style = resolve_style(self.snapshot.view_family, self._draft_style_id)
        params = self.__dict__.get("_restored_style_params", {}).get(style.style_id)
        return replace(style, params=params) if params is not None else style

    def _compute_cbar_default_center(self, overrides):
        """按当前样式与输出尺寸计算色带默认中心（画布 %）；无色带返回 None。"""
        if self.snapshot is None:
            return None
        family = self.snapshot.view_family
        if family not in ("2d", "3d"):
            return None
        clean = {
            k: v for k, v in (overrides or {}).items()
            if k not in ("colorbar_cx", "colorbar_cy")
        }
        try:
            options = self._collect_output_options()
            return default_colorbar_center(
                self._current_style().params, clean, family,
                float(options.width_mm), options.resolved_height_mm(family),
            )
        except Exception:  # noqa: BLE001 - 布局失败时不刷新中心初值
            return None

    def _refresh_center_defaults_if_untouched(self):
        """用户未手动指定中心时，X/Y 初值跟随布局默认（位置/长度/画布变化）。"""
        if self._center_dirty or self.snapshot is None:
            return
        ov = {
            k: v for k, v in self._collect_overrides_from_ui().items()
            if k not in ("colorbar_cx", "colorbar_cy")
        }
        center = self._compute_cbar_default_center(ov)
        if center is None:
            return
        self.spin_cbar_cx.blockSignals(True)
        self.spin_cbar_cy.blockSignals(True)
        try:
            self.spin_cbar_cx.setValue(round(center[0], 2))
            self.spin_cbar_cy.setValue(round(center[1], 2))
        finally:
            self.spin_cbar_cx.blockSignals(False)
            self.spin_cbar_cy.blockSignals(False)

    def _on_center_changed(self, *_args):
        self._center_dirty = True
        self.preview_label.set_colorbar_center(
            self.spin_cbar_cx.value(), self.spin_cbar_cy.value(),
        )
        rect = self.preview_label.colorbar_rect()
        if rect is not None:
            self._sync_colorbar_center_from_preview(rect)
        self._on_tune_changed()

    def _set_colorbar_position_ui(self, cx, cy):
        for box, value in ((self.spin_cbar_cx, cx), (self.spin_cbar_cy, cy)):
            previous = box.blockSignals(True)
            box.setValue(float(value))
            box.blockSignals(previous)

    def _sync_colorbar_center_from_preview(self, rect):
        self._set_colorbar_position_ui(
            (rect[0] + rect[2] / 2.) * 100., (rect[1] + rect[3] / 2.) * 100.,
        )
        if self._center_dirty:
            self._draft_overrides.update(
                colorbar_cx=float(self.spin_cbar_cx.value()),
                colorbar_cy=float(self.spin_cbar_cy.value()),
            )

    def _on_colorbar_dragged(self, cx, cy):
        if self.snapshot is None or self.snapshot.view_family not in ("2d", "3d"):
            return
        self._colorbar_drag_active = True
        self._center_dirty = True
        self._debounce.stop()
        self._set_colorbar_position_ui(cx, cy)
        self._draft_overrides = self._collect_overrides_from_ui()
        self.btn_export.setEnabled(False)

    def _on_colorbar_drag_finished(self):
        if self._colorbar_drag_active:
            self._colorbar_drag_active = False
            self._on_tune_changed()

    def _on_annotation_dragged(self, name, cx, cy):
        if (self.snapshot is None or name not in DRAGGABLE_TEXT_IDS
                or (name == "zlabel" and self.snapshot.view_family != "3d")):
            return
        self._annotation_drag_active = name
        self._debounce.stop()
        self._draft_overrides.update({
            f"{name}_cx": float(cx), f"{name}_cy": float(cy),
        })
        self.btn_export.setEnabled(False)

    def _on_annotation_drag_finished(self, name):
        if self._annotation_drag_active == name:
            self._annotation_drag_active = None
            self._on_tune_changed()

    def _orientation_default_center(self, overrides):
        if self.snapshot is None or self.snapshot.view_family != "3d":
            return (50., 50.)
        options = self._collect_output_options()
        try:
            return default_orientation_center(
                self._current_style().params, overrides,
                float(options.width_mm), options.resolved_height_mm("3d"),
            )
        except RenderError:
            # 过小画布交给预览流程显示错误，控件同步仍应能完成。
            return (50., 50.)

    def _update_orientation_controls(self):
        enabled = (self.snapshot is not None and self.snapshot.view_family == "3d"
                   and self.chk_orientation.isChecked())
        for widget in (self.spin_orientation_cx, self.spin_orientation_cy,
                       self.btn_orientation_auto):
            widget.setEnabled(enabled)

    def _set_orientation_position_ui(self, cx, cy):
        for box, value in ((self.spin_orientation_cx, cx), (self.spin_orientation_cy, cy)):
            previous = box.blockSignals(True)
            box.setValue(float(value))
            box.blockSignals(previous)

    def _sync_orientation_center_from_preview(self, rect):
        cx = (rect[0] + rect[2] / 2.) * 100.
        cy = (rect[1] + rect[3] / 2.) * 100.
        self._set_orientation_position_ui(cx, cy)
        if self._orientation_position_dirty:
            self._draft_overrides.update(
                orientation_cx=float(self.spin_orientation_cx.value()),
                orientation_cy=float(self.spin_orientation_cy.value()),
            )

    def _on_orientation_position_changed(self, *_args):
        if self.snapshot is None or self.snapshot.view_family != "3d":
            return
        self._orientation_position_dirty = True
        self.preview_label.set_orientation_center(
            self.spin_orientation_cx.value(), self.spin_orientation_cy.value(),
        )
        rect = self.preview_label.orientation_rect()
        if rect is not None:
            self._sync_orientation_center_from_preview(rect)
        self._on_tune_changed()

    def _on_orientation_auto(self, *_args):
        self._orientation_position_dirty = False
        self._draft_overrides.pop("orientation_cx", None)
        self._draft_overrides.pop("orientation_cy", None)
        self._set_orientation_position_ui(*self._orientation_default_center(self._draft_overrides))
        self._on_tune_changed()

    def _on_orientation_dragged(self, cx, cy):
        if self.snapshot is None or self.snapshot.view_family != "3d":
            return
        self._orientation_drag_active = True
        self._orientation_position_dirty = True
        self._debounce.stop()
        self._set_orientation_position_ui(cx, cy)
        self._draft_overrides = self._collect_overrides_from_ui()
        self.btn_export.setEnabled(False)

    def _on_orientation_drag_finished(self):
        if self._orientation_drag_active:
            self._orientation_drag_active = False
            self._on_tune_changed()

    # ------------------------------------------------- 色带几何：按位置记忆

    def _current_cbar_position(self) -> str:
        return {0: "right", 1: "left", 2: "top", 3: "bottom"}[
            self.combo_cbar_pos.currentIndex()
        ]

    def _default_center_for_position(self, position: str, geometry_overrides):
        """指定位置 + 几何参数下的色带默认中心（画布 %）。"""
        ov = dict(geometry_overrides or {})
        ov["colorbar_position"] = position
        return self._compute_cbar_default_center(ov)

    def _stash_cbar_geometry(self, position: str):
        """把当前 UI 上的色带几何参数（长度/厚度/中心）收存到该位置名下。"""
        if self.snapshot is None:
            return
        entry: Dict[str, Any] = {}
        length = int(self.spin_cbar_len.value())
        if length != 100:
            entry["colorbar_length"] = length
        thick = float(self.spin_cbar_thick.value())
        default_thick = float(
            self._current_style().params.get("colorbar_thickness_mm", 2.2)
        )
        if abs(thick - default_thick) > 1e-6:
            entry["colorbar_thickness"] = thick
        center = self._default_center_for_position(position, entry)
        if center is not None and self._center_dirty:
            cxv = float(self.spin_cbar_cx.value())
            cyv = float(self.spin_cbar_cy.value())
            if abs(cxv - round(center[0], 2)) > 0.004:
                entry["colorbar_cx"] = cxv
            if abs(cyv - round(center[1], 2)) > 0.004:
                entry["colorbar_cy"] = cyv
        self._cbar_pos_memory[position] = entry

    def _apply_cbar_geometry(self, position: str):
        """把该位置记忆的几何参数（或默认值）写入 UI。"""
        entry = self._cbar_pos_memory.get(position, {})
        params = self._current_style().params
        spins = (
            self.spin_cbar_len, self.spin_cbar_thick,
            self.spin_cbar_cx, self.spin_cbar_cy,
        )
        for w in spins:
            w.blockSignals(True)
        try:
            self.spin_cbar_len.setValue(int(entry.get("colorbar_length", 100)))
            self.spin_cbar_thick.setValue(float(entry.get(
                "colorbar_thickness", params.get("colorbar_thickness_mm", 2.2)
            )))
            center = self._default_center_for_position(position, entry)
            if center is not None:
                self.spin_cbar_cx.setValue(
                    round(float(entry.get("colorbar_cx", center[0])), 2)
                )
                self.spin_cbar_cy.setValue(
                    round(float(entry.get("colorbar_cy", center[1])), 2)
                )
            self._center_dirty = "colorbar_cx" in entry or "colorbar_cy" in entry
        finally:
            for w in spins:
                w.blockSignals(False)

    def _on_cbar_position_changed(self, *_args):
        """切换色带位置：收存旧位置的一套几何参数，换入新位置的一套。"""
        if self.snapshot is None:
            return
        old = self._cbar_pos_current
        new = self._current_cbar_position()
        if old != new:
            self._stash_cbar_geometry(old)
            self._apply_cbar_geometry(new)
            self._cbar_pos_current = new
        self._on_tune_changed()

    def _on_card_clicked(self, style_id: str):
        if style_id == self._draft_style_id:
            return
        # 切换样式不带入上一样式的覆盖参数（plan §4.1）
        is_1d = self.snapshot is not None and self.snapshot.view_family == "1d"
        if is_1d:
            self._page_style_drafts[self._draft_style_id] = dict(self._draft_overrides)
        self._draft_style_id = style_id
        drafts = self._page_style_drafts if is_1d else self._committed_overrides
        self._draft_overrides = dict(drafts.get(style_id, {}))
        if is_1d:
            self.curve_editor.style = self._current_style()
            self.curve_editor.refresh()
        self._sync_tune_ui_from_draft()
        if is_1d:
            self.curve_editor.record_external()
        self.cards[style_id].setChecked(True)
        self._regenerate_previews()

    def _on_tune_changed(self, *_args):
        if self.snapshot is None:
            return
        self._update_orientation_controls()
        self._refresh_center_defaults_if_untouched()
        self._draft_overrides = self._collect_overrides_from_ui()
        if self.snapshot.view_family == "1d":
            self.curve_editor.record_external()
        self._invalidate_preview()
        self._remember_page()
        self._debounce.start()

    def _invalidate_preview(self):
        self._preview_revision += 1
        self._big_ready = False
        self.preview_label.set_orientation_interactive(False)
        self.preview_label.set_colorbar_interactive(False)
        for name in DRAGGABLE_TEXT_IDS:
            self.preview_label.set_annotation_interactive(name, False)
        self._sync_export_button()

    def _remember_page(self):
        if self.snapshot is None or not self._draft_style_id:
            return
        if self.snapshot.view_family != "1d":
            self._image_drafts[self.snapshot.source_page_id] = self._draft_style_id, dict(self._draft_overrides)
            return
        self._page_style_drafts[self._draft_style_id] = dict(self._draft_overrides)
        self.session.pages[self.snapshot.source_page_id] = {
            "presentation": self.presentation.clone(), "style_id": self._draft_style_id,
            "drafts": copy.deepcopy(self._page_style_drafts),
        }

    def _on_presentation_changed(self):
        self._invalidate_preview()
        self._remember_page()
        self._debounce.start()

    def _on_editor_validity(self, valid, message):
        self._editor_valid = valid
        self._sync_export_button()
        if message:
            self._set_status(message)

    def _apply_1d_preset(self, preset):
        valid_ids = {s.style_id for s in styles_for_family("1d")}
        style_id = preset.get("style_id")
        scientific = {k: v for k, v in self._draft_overrides.items()
                      if k in ("title_text", "xlabel_text", "ylabel_text", "panel_label")}
        if style_id in valid_ids:
            self._page_style_drafts[self._draft_style_id] = dict(self._draft_overrides)
            self._draft_style_id = style_id
            self.curve_editor.style = self._current_style()
        self._draft_overrides = {**validate_overrides("1d", preset.get("overrides", {})), **scientific}
        self._rebuild_cards()
        self._sync_tune_ui_from_draft()
        self.curve_editor.refresh()
        self._on_presentation_changed()

    def _restore_1d_external(self, style_id, overrides):
        self._draft_style_id = style_id
        self._draft_overrides = dict(overrides)
        self._rebuild_cards()
        self._sync_tune_ui_from_draft()

    def _reset_1d_external(self):
        self._draft_overrides = {}
        self._sync_tune_ui_from_draft()

    def forget_page(self, page_id):
        self._page_languages.pop(page_id, None)
        self._image_drafts.pop(page_id, None)
        self.session.forget_page(page_id)
        if self.snapshot is not None and self.snapshot.source_page_id == page_id:
            self.clear_session(clear_pages=False)

    def clear_session(self, clear_pages=True):
        if clear_pages:
            self._page_languages.clear()
            self._image_drafts.clear()
            self.session.clear()
        self.snapshot = None
        self.curve_editor.snapshot = None
        self._page_style_drafts.clear()
        self._debounce.stop()
        self._invalidate_preview()
        self.close()

    def _reset_style_overrides(self):
        self._draft_overrides = {}
        self._sync_tune_ui_from_draft()
        self._invalidate_preview()
        self._debounce.start()

    def _toggle_tune_panel(self, checked):
        self.tune_panel.setVisible(checked)
        self.tune_toggle.setText("微调（选中样式） ▴" if checked else "微调（选中样式） ▾")

    # ------------------------------------------------------------- 输出偏好

    def _auto_curve_height(self):
        return bool(self.snapshot is not None and self.snapshot.view_family == "1d"
                    and self.snapshot.payload.get("curve_view"))

    def _persist_output_options(self, options):
        if self._auto_curve_height():
            # 高度偏好由所有视图族共享，1D 自动排版仅影响本次图片。
            options = options.with_updates(height_mm=output_options_for(self.settings, "1d").height_mm)
        persist_output_options(self.settings, options)

    def _load_output_options_ui(self):
        from bandscope.exporting.publication_models import recommended_path_slice_size_mm

        options = output_options_for(self.settings, self.snapshot.view_family)
        restored = self._restored_publication_for(self.snapshot.source_page_id)
        if restored.get("output"):
            options = OutputOptions.from_json(json.dumps(restored["output"]))
        elif getattr(self.snapshot, "view", None) == "path_slice":
            rec_w, rec_h = recommended_path_slice_size_mm(self.snapshot)
            options = options.with_updates(width_mm=rec_w, height_mm=rec_h)
        widgets = [
            self.combo_width, self.spin_width, self.spin_height,
            self.combo_dpi, self.spin_dpi, self.combo_format,
            self.chk_transparent, self.combo_language,
        ]
        for w in widgets:
            w.blockSignals(True)
        try:
            language = resolve_language(self._page_languages.get(self.snapshot.source_page_id), restored)
            self.combo_language.setCurrentIndex(self.combo_language.findData(language))
            self.chk_transparent.setChecked(bool(options.transparent))
            width = float(options.width_mm)
            if abs(width - 89.0) < 1e-6:
                self.combo_width.setCurrentIndex(0)
                self.spin_width.setVisible(False)
            elif abs(width - 183.0) < 1e-6:
                self.combo_width.setCurrentIndex(1)
                self.spin_width.setVisible(False)
            else:
                self.combo_width.setCurrentIndex(2)
                self.spin_width.setVisible(True)
            self.spin_width.setValue(width)
            self.spin_height.setValue(options.resolved_height_mm(self.snapshot.view_family))
            self.spin_height.setVisible(not self._auto_curve_height())
            self.auto_height_label.setVisible(self._auto_curve_height())
            if int(options.dpi) == 300:
                self.combo_dpi.setCurrentIndex(0)
                self.spin_dpi.setVisible(False)
            elif int(options.dpi) == 600:
                self.combo_dpi.setCurrentIndex(1)
                self.spin_dpi.setVisible(False)
            else:
                self.combo_dpi.setCurrentIndex(2)
                self.spin_dpi.setVisible(True)
            self.spin_dpi.setValue(int(options.dpi))

            self.combo_format.clear()
            formats = FAMILY_FORMATS.get(self.snapshot.view_family, ("png",))
            ai_available = illustrator_available()
            tooltips = {
                "pdf": "Illustrator 可直接打开；文字、曲线和标注保持矢量，热图与 3D 主体保留栅格。",
                "svg": "Illustrator 可直接打开；文字保持可编辑，所需字体需在本机安装。",
                "ai": "通过本机 Adobe Illustrator 将 PDF 转换为原生 .ai 文件。",
            }
            for name in formats:
                self.combo_format.addItem(name.upper(), name)
                index = self.combo_format.count() - 1
                item = self.combo_format.model().item(index)
                item.setToolTip(tooltips.get(name, "高分辨率位图。"))
                if name == "ai" and not ai_available:
                    item.setEnabled(False)
                    item.setToolTip("未检测到 Adobe Illustrator；可使用 PDF 或 SVG 导出。")
            selected_index = self.combo_format.findData(options.fmt)
            if options.fmt == "ai" and not ai_available:
                selected_index = 0
            self.combo_format.setCurrentIndex(max(0, selected_index))
        finally:
            for w in widgets:
                w.blockSignals(False)

    def _collect_output_options(self) -> OutputOptions:
        width_idx = self.combo_width.currentIndex()
        width = 89.0 if width_idx == 0 else (183.0 if width_idx == 1 else float(self.spin_width.value()))
        dpi_idx = self.combo_dpi.currentIndex()
        dpi = 300 if dpi_idx == 0 else (600 if dpi_idx == 1 else int(self.spin_dpi.value()))
        fmt = str(self.combo_format.currentData() or "png")
        if fmt == "ai" and not illustrator_available():
            fmt = "png"
        formats = FAMILY_FORMATS.get(self.snapshot.view_family, ("png",))
        if fmt not in formats:
            fmt = "png"
        return OutputOptions(
            width_mm=float(width),
            height_mm=None if self._auto_curve_height() else float(self.spin_height.value()),
            dpi=int(dpi),
            fmt=fmt,
            transparent=bool(self.chk_transparent.isChecked()),
            language=self.combo_language.currentData(),
        )

    def _on_language_changed(self, *_args):
        if self.snapshot is None:
            return
        self._page_languages[self.snapshot.source_page_id] = self.combo_language.currentData()
        # A language choice must not commit size/style preferences or turn
        # the previous translated defaults into literal user overrides.
        edits = (self.edit_title, *self.axis_edits)
        keys = ("title_text", *AXIS_LABEL_OVERRIDE_KEYS)
        for edit, key, text in zip(edits, keys, (self._auto_title(), *self._auto_axis_labels())):
            if key not in self._draft_overrides:
                with QSignalBlocker(edit):
                    edit.setText(text)
        self._invalidate_preview()
        self._debounce.start()

    def _on_output_changed(self, *_args):
        if self.snapshot is None:
            return
        # 画布尺寸变化会移动色带默认中心：未手动指定时刷新 X/Y 初值
        self._refresh_center_defaults_if_untouched()
        custom_width = self.combo_width.currentIndex() == 2
        custom_dpi = self.combo_dpi.currentIndex() == 2
        self.spin_width.setVisible(custom_width)
        self.spin_dpi.setVisible(custom_dpi)
        if self.combo_width.currentIndex() == 0:
            self.spin_width.setValue(89.0)
        elif self.combo_width.currentIndex() == 1:
            self.spin_width.setValue(183.0)
        if self.combo_dpi.currentIndex() == 0:
            self.spin_dpi.setValue(300)
        elif self.combo_dpi.currentIndex() == 1:
            self.spin_dpi.setValue(600)
        # 尺寸/DPI/格式是独立输出偏好，立即持久化；恢复样式默认不重置它们
        self._persist_output_options(self._collect_output_options())
        self._invalidate_preview()
        self._debounce.start()

    # ------------------------------------------------------------- 预览生成

    def _preview_key(self, style_id: str, dpi: int, overrides=None) -> Tuple:
        ov = self._draft_overrides if overrides is None else overrides
        options = self._collect_output_options()
        return (
            self.snapshot.snapshot_id,
            style_id,
            overrides_signature(ov),
            options.signature(self.snapshot.view_family),
            int(dpi),
            self.curve_editor.output_presentation().signature() if self.snapshot.view_family == "1d" else None,
        )

    def _cache_put(self, key, payload: bytes, orientation=None):
        if len(self._preview_cache) >= CACHE_LIMIT:
            old_key = next(iter(self._preview_cache))
            self._preview_cache.pop(old_key)
            self._orientation_previews.pop(old_key, None)
        self._preview_cache[key] = payload
        if orientation is not None:
            self._orientation_previews[key] = orientation
        else:
            self._orientation_previews.pop(key, None)

    def _regenerate_previews(self):
        if self.snapshot is None:
            return
        if self._busy_3d:
            self._pending_regenerate = True
            return
        self._preview_revision += 1
        self._pool.clear()  # Drop queued renders from older revisions; running results are rejected below.
        self._big_ready = False
        if self._auto_curve_height():
            self._curve_height_mm = None
            self.auto_height_label.setText("自动计算中…")
        self.preview_label.set_orientation_interactive(False)
        self.preview_label.set_colorbar_interactive(False)
        for name in DRAGGABLE_TEXT_IDS:
            self.preview_label.set_annotation_interactive(name, False)
        self._sync_export_button()
        options = self._collect_output_options()
        family = self.snapshot.view_family
        styles = styles_for_family(family)
        order = [self._draft_style_id] + [
            s.style_id for s in styles if s.style_id != self._draft_style_id
        ]
        self._set_status("正在生成预览…")

        if family == "3d":
            self._render_3d_preview_batch(order, styles, options)
            return

        presentation = self.curve_editor.output_presentation() if family == "1d" else None
        for style_id in order:
            style = next(s for s in styles if s.style_id == style_id)
            overrides = (
                dict(self._draft_overrides)
                if style_id == self._draft_style_id
                else dict(self._committed_overrides.get(style_id, {}))
            )
            for tier_dpi, is_large in ((CARD_DPI, False), (LARGE_DPI, True)):
                if is_large and style_id != self._draft_style_id:
                    continue  # 大图只生成选中样式
                key = self._preview_key(style_id, tier_dpi, overrides)
                if key in self._preview_cache:
                    self._apply_preview(style_id, tier_dpi, self._preview_cache[key],
                                        self._orientation_previews.get(key))
                    continue
                task = _PreviewTask(
                    key, self._preview_revision, self.snapshot, style,
                    overrides, options, tier_dpi,
                    presentation,
                )
                task.signals.done.connect(self._on_preview_done)
                task.signals.failed.connect(self._on_preview_failed)
                self._pool.start(task)

    def _render_3d_preview_batch(self, order, styles, options):
        """3D 预览在 GUI 线程串行渲染（独立 off-screen 场景）。"""
        self._busy_3d = True
        self._pending_regenerate = False
        revision = self._preview_revision
        QApplication.setOverrideCursor(QCursor(Qt.WaitCursor))
        try:
            for style_id in order:
                if revision != self._preview_revision:
                    break  # 期间参数已变化，放弃旧批次
                style = next(s for s in styles if s.style_id == style_id)
                overrides = (
                    dict(self._draft_overrides)
                    if style_id == self._draft_style_id
                    else dict(self._committed_overrides.get(style_id, {}))
                )
                for tier_dpi, is_large in ((CARD_DPI, False), (LARGE_DPI, True)):
                    if is_large and style_id != self._draft_style_id:
                        continue
                    key = self._preview_key(style_id, tier_dpi, overrides)
                    if key in self._preview_cache:
                        self._apply_preview(style_id, tier_dpi, self._preview_cache[key],
                                            self._orientation_previews.get(key))
                        continue
                    try:
                        fig = render_snapshot(
                            self.snapshot, style, overrides, options, dpi=tier_dpi
                        )
                        try:
                            buffer = io.BytesIO()
                            fig.savefig(
                                buffer, format="png",
                                dpi=int(fig.get_dpi()), **background_kwargs(options),
                            )
                            payload = buffer.getvalue()
                            orientation = _draggable_preview_layers(fig, options) if is_large else None
                        finally:
                            fig.clear()
                        self._cache_put(key, payload, orientation)
                        if revision == self._preview_revision:
                            self._apply_preview(style_id, tier_dpi, payload, orientation)
                    except Exception as exc:  # noqa: BLE001
                        if revision == self._preview_revision:
                            self._set_status(f"预览失败：{exc}")
                QApplication.processEvents()
        finally:
            QApplication.restoreOverrideCursor()
            self._busy_3d = False
        if self._pending_regenerate:
            self._pending_regenerate = False
            self._regenerate_previews()

    @pyqtSlot(object, int, bytes, object)
    def _on_preview_done(self, key, revision, payload, layers=None):
        if self.snapshot is None or key[0] != self.snapshot.snapshot_id:
            return  # 过期快照结果丢弃
        if revision != self._preview_revision:
            return  # 过期预览结果丢弃
        self._cache_put(key, payload, layers)
        self._apply_preview(key[1], key[4], payload, layers)

    @pyqtSlot(object, int, str)
    def _on_preview_failed(self, key, revision, message):
        if self.snapshot is None or key[0] != self.snapshot.snapshot_id:
            return
        if revision != self._preview_revision:
            return
        style_id, dpi = key[1], key[4]
        if dpi == CARD_DPI:
            if style_id in self.cards:
                self.cards[style_id].set_error(message)
            return
        if style_id == self._draft_style_id and dpi == LARGE_DPI:
            self._clear_big_preview("当前图片无法预览，请检查导出设置。")
            self.auto_height_label.setText("无法计算")
            self._set_status(f"预览失败：{message}")

    def _apply_preview(self, style_id: str, dpi: int, payload: bytes, orientation=None):
        pixmap = QPixmap()
        pixmap.loadFromData(payload)
        if pixmap.isNull():
            return
        # 透明预览无可见底色，合成到棋盘格后才能看出透明区域
        pixmap = _composite_preview(pixmap, bool(self._collect_output_options().transparent))
        if dpi == CARD_DPI and style_id in self.cards:
            card_w = self.cards[style_id].width() - 20
            scaled = pixmap.scaledToWidth(card_w, Qt.SmoothTransformation)
            self.cards[style_id].set_preview(scaled)
        if dpi == LARGE_DPI and style_id == self._draft_style_id:
            if isinstance(orientation, _CurvePreview):
                self._curve_height_mm = orientation.height_mm
                self.auto_height_label.setText(f"{self._curve_height_mm:.2f} mm（自动）")
                orientation = orientation.layers
            self.preview_label.clear_orientation()
            self.preview_label.clear_colorbar()
            for name in DRAGGABLE_TEXT_IDS:
                self.preview_label.clear_annotation(name)
            if orientation is None:
                self._set_big_preview(pixmap)
            else:
                if isinstance(orientation, tuple):
                    rect, background, overlay = orientation
                    orientation = {"background": background, "orientation": (rect, overlay)}
                base_pixmap = QPixmap()
                base_pixmap.loadFromData(orientation["background"])
                self._set_big_preview(_composite_preview(
                    base_pixmap, bool(self._collect_output_options().transparent),
                ))
                if "colorbar" in orientation:
                    rect, bounds, overlay = orientation["colorbar"]
                    marker_pixmap = QPixmap()
                    marker_pixmap.loadFromData(overlay)
                    self.preview_label.set_colorbar_preview(marker_pixmap, rect, bounds)
                    self._sync_colorbar_center_from_preview(rect)
                if "orientation" in orientation:
                    rect, overlay = orientation["orientation"]
                    marker_pixmap = QPixmap()
                    marker_pixmap.loadFromData(overlay)
                    self.preview_label.set_orientation_preview(marker_pixmap, rect)
                    self._sync_orientation_center_from_preview(rect)
                for name in DRAGGABLE_TEXT_IDS:
                    if name not in orientation:
                        continue
                    rect, overlay = orientation[name]
                    text_pixmap = QPixmap()
                    text_pixmap.loadFromData(overlay)
                    self.preview_label.set_annotation_preview(name, text_pixmap, rect)
            self._big_ready = True
            self.preview_label.set_orientation_interactive(self.preview_label.orientation_rect() is not None)
            self.preview_label.set_colorbar_interactive(self.preview_label.colorbar_rect() is not None)
            for name in DRAGGABLE_TEXT_IDS:
                self.preview_label.set_annotation_interactive(
                    name, self.preview_label.annotation_rect(name) is not None
                )
            self._sync_export_button()
            self._preview_status_active = True
            self.retranslate_ui()

    def _set_status(self, text):
        self._preview_status_active = False
        self.status_label.setText(text)

    def retranslate_ui(self):
        # The style name is a nested UI string, never a translated plot label.
        if self._preview_status_active and self.snapshot is not None:
            style = self._current_style()
            style_name = f"{style.view_family.upper()} · {tr(style.name)}"
            self.status_label.setText(tr(
                "预览就绪：{v1}（与导出文件同一排版）", scope="builtin.export", v1=style_name,
            ))

    def _set_big_preview(self, pixmap: QPixmap):
        self._big_pixmap = pixmap
        self._refresh_big_preview()

    def _refresh_big_preview(self):
        pixmap = getattr(self, "_big_pixmap", None)
        if pixmap is None:
            return
        if self._fit_to_window:
            view = self.preview_scroll.viewport().size()
            if view.width() < 60 or view.height() < 60:
                # 布局尚未完成（面板未 show 时 viewport 极小）：延迟重试
                if self.isVisible():
                    QTimer.singleShot(60, self._refresh_big_preview)
                return
            scaled = pixmap.scaled(
                view, Qt.KeepAspectRatio, Qt.SmoothTransformation
            )
            self.preview_label.setPixmap(scaled)
        else:
            self.preview_label.setPixmap(pixmap)
        self.preview_label.adjustSize()

    def _toggle_fit(self):
        self._fit_to_window = not self._fit_to_window
        self.fit_toggle.setText("适应窗口" if not self._fit_to_window else "100% 像素")
        self._refresh_big_preview()

    def resizeEvent(self, event):
        super().resizeEvent(event)
        if self._fit_to_window:
            self._refresh_big_preview()

    # ------------------------------------------------------------- 动作

    def _on_update_preview(self):
        """重新冻结当前主页面科学状态，并按新视图族加载样式库。"""
        try:
            snapshot = self._capture_snapshot()
        except ExportError as exc:
            self.show_message("无法导出图片", str(exc))
            return
        except Exception as exc:  # noqa: BLE001 - 槽函数绝不允许异常逃逸
            self.show_message(
                "无法导出图片", f"{type(exc).__name__}: {exc}"
            )
            return
        try:
            self._adopt_snapshot(snapshot)
        except Exception as exc:  # noqa: BLE001
            self.show_message(
                "无法生成预览", f"{type(exc).__name__}: {exc}"
            )

    def _on_export(self):
        """导出面板冻结的快照；写入成功后提交该视图族偏好。"""
        if self.snapshot is None or not self._big_ready or not self._editor_valid:
            return  # 正式预览未就绪时不可导出
        style = self._current_style()
        options = self._collect_output_options()
        if self._auto_curve_height():
            options = options.with_updates(height_mm=self._curve_height_mm)
        kwargs = {"presentation": self.curve_editor.output_presentation()} if self.snapshot.view_family == "1d" else {}
        filters = {
            "png": "PNG (*.png)", "pdf": "PDF (*.pdf)",
            "svg": "SVG (*.svg)", "ai": "Adobe Illustrator (*.ai)",
        }[options.fmt]
        default_name = default_filename(self.snapshot, style, options)
        path, selected = QFileDialog.getSaveFileName(
            self, "导出图片", default_name, filters
        )
        if not path:
            return  # 取消路径选择：保留草稿，不提交偏好
        path = self.sanitize_save_path(path, selected)
        save_recipe = self.chk_view_recipe.isChecked()
        if save_recipe and Path(sidecar_path(path)).exists():
            answer = QMessageBox.question(self, "替换复现文件", "同名复现文件已存在，将与图片一起替换，是否继续？",
                                          QMessageBox.Yes | QMessageBox.Cancel, QMessageBox.Cancel)
            if answer != QMessageBox.Yes:
                return

        QApplication.setOverrideCursor(QCursor(Qt.WaitCursor))
        self.btn_export.setEnabled(False)
        self._set_status("正在渲染并调用 Illustrator…" if options.fmt == "ai" else "正在渲染并写入文件…")
        QApplication.processEvents()
        try:
            if save_recipe:
                export_pair(self.snapshot, style, self._draft_overrides, options, path,
                            render=render_and_save, **kwargs)
            else:
                render_and_save(self.snapshot, style, self._draft_overrides, options, path, **kwargs)
        except (ExportError, RenderError, IllustratorError, OSError, ValueError, RecipeError) as exc:
            self._set_status(f"导出失败：{exc}")
            self.show_message("导出失败", str(exc))
            return  # 不提交草稿，不提示成功
        except Exception as exc:  # noqa: BLE001 - 槽函数绝不允许异常逃逸
            self._set_status(f"导出失败：{type(exc).__name__}: {exc}")
            self.show_message(
                "导出失败", f"{type(exc).__name__}: {exc}"
            )
            return
        finally:
            QApplication.restoreOverrideCursor()
            self._sync_export_button()

        commit_style(
            self.settings,
            self.snapshot.view_family,
            style.style_id,
            self._draft_overrides,
        )
        self._cbar_pos_memory.clear()  # 导出成功后清空各位置几何记忆
        self._committed_overrides[style.style_id] = dict(self._draft_overrides)
        if self.snapshot.view_family == "1d":
            save_presentation(self.settings, style.style_id, self.presentation)
            self._remember_page()
        self.cards[style.style_id].set_tuned(bool(self._draft_overrides))
        self._persist_output_options(options)
        self.update_screenshot_tooltip()
        self._set_status(f"已导出图片和复现文件：{path}" if save_recipe else f"已导出：{path}")
        self.toast_success("图片已导出", path)

    # ------------------------------------------------------------- 关闭

    def closeEvent(self, event):
        self._remember_page()
        self._debounce.stop()
        self._preview_revision += 1  # 使在途结果失效（协作式取消）
        self._pool.clear()
        self._cbar_pos_memory.clear()  # 面板关闭即清空各位置几何记忆
        super().closeEvent(event)

    def reject(self):
        self._remember_page()
        self._debounce.stop()
        self._preview_revision += 1
        self._pool.clear()
        super().reject()
