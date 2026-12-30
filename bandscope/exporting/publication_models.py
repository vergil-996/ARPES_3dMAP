# -*- coding: utf-8 -*-
"""图片导出：样式注册表、输出选项、坐标来源标签与偏好持久化。

设计依据 design/publication_export_research_plan_2026-09-21.md（v2）：

- 模板就是样式。同一视图族（3d/2d/1d）内提供三种可直观比较的样式；
  样式只改变边框、色条排布、刻度密度、字体、线条和留白，不改变科学内容。
- 样式及 overrides 按视图族和 style_id 记录；尺寸/DPI/格式属于输出偏好，
  恢复样式默认不重置它们。
- 坐标/单位标签必须诚实：有显式单位元数据才标单位；有坐标无数值单位时
  不猜单位；缺失坐标（索引回退）时使用中性 index 标签，不编造 eV/Å⁻¹。
  唯一例外是时间轴：来源没声明单位时按 fs 标注（实验室约定，见
  ``bandscope.core.axis_units``）。
"""
from __future__ import annotations

import json
from dataclasses import dataclass, field, replace
from typing import Any, Dict, Mapping, Optional, Tuple

from bandscope.core.axis_units import axis_label, resolve_axis_unit
from bandscope.exporting.publication_text import resolve_language

STYLE_SCHEMA_VERSION = 1
SETTINGS_PREFIX = "publication_export/v1"

# ---------------------------------------------------------------------------
# 视图族
# ---------------------------------------------------------------------------

VIEW_TO_FAMILY = {
    "3d": "3d",
    "2d": "2d",
    "path_slice": "2d",
    "1d": "1d",
    "1d_comparison": "1d",
    "waterfall": "1d",
}

FAMILY_DEFAULT_SIZE_MM = {
    "3d": (89.0, 85.0),
    "2d": (89.0, 75.0),
    "1d": (89.0, 65.0),
}

FAMILY_LABELS = {"3d": "3D 视图", "2d": "2D 视图", "1d": "1D 视图"}

OUTPUT_FORMATS = ("png", "pdf", "svg", "ai")
FAMILY_FORMATS = {family: OUTPUT_FORMATS for family in FAMILY_LABELS}


def view_family_for(view: str) -> Optional[str]:
    return VIEW_TO_FAMILY.get(str(view))


def recommended_path_slice_size_mm(
    snapshot,
    *,
    base_width_mm: Optional[float] = None,
    base_height_mm: Optional[float] = None,
    max_width_mm: float = 183.0,
) -> Tuple[float, float]:
    """按路径切片的物理/绘制比例推导默认画布尺寸 (width_mm, height_mm)。

    宽路径优先沿水平方向扩展至多双栏宽度（183 mm），超宽路径再按比例收窄高度；
    窄路径保持默认宽度并按比例增高。缺少比例或范围信息时回退 2D 默认尺寸。
    """
    default_w, default_h = FAMILY_DEFAULT_SIZE_MM["2d"]
    ref_w = float(default_w if base_width_mm is None else base_width_mm)
    ref_h = float(default_h if base_height_mm is None else base_height_mm)
    payload = getattr(snapshot, "payload", None) or {}
    raw_aspect = payload.get("aspect")
    ext = payload.get("extent")
    if raw_aspect is None or not isinstance(ext, (list, tuple)) or len(ext) < 4:
        return ref_w, ref_h
    try:
        aspect = float(raw_aspect)
        span_k = abs(float(ext[1]) - float(ext[0]))
        span_e = abs(float(ext[3]) - float(ext[2]))
    except (TypeError, ValueError):
        return ref_w, ref_h
    if aspect <= 0.0 or span_k <= 0.0 or span_e <= 0.0:
        return ref_w, ref_h
    box_ratio = span_k / (aspect * span_e)
    if not (box_ratio > 0.0):
        return ref_w, ref_h
    has_cbar = bool(payload.get("path_colorbar"))
    show_labels = bool(payload.get("show_labels", True))
    overhead_x = 11.0 + 15.0 + (2.2 + 2.5 if has_cbar else 0.0)
    overhead_y = 8.0 + (13.0 if show_labels else 9.0)
    base_plot_w = max(20.0, ref_w - overhead_x)
    base_plot_h = max(20.0, ref_h - overhead_y)
    if box_ratio >= 1.0:
        target_w = base_plot_h * box_ratio + overhead_x
        if target_w <= max_width_mm:
            width_mm = target_w
            height_mm = ref_h
        else:
            width_mm = max_width_mm
            height_mm = (max_width_mm - overhead_x) / box_ratio + overhead_y
    else:
        width_mm = ref_w
        height_mm = base_plot_w / box_ratio + overhead_y
    width_mm = round(max(20.0, min(300.0, float(width_mm))), 1)
    height_mm = round(max(20.0, min(300.0, float(height_mm))), 1)
    return width_mm, height_mm


# ---------------------------------------------------------------------------
# 输出选项（与样式分开保存）
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class OutputOptions:
    """输出物理参数。height_mm 为 None 时使用视图族默认高度。"""

    width_mm: float = 89.0
    height_mm: Optional[float] = None
    dpi: int = 600
    fmt: str = "png"
    # 透明背景：导出时不填充白底。PNG 写入 alpha 通道，PDF/SVG 页面底色留空，
    # 便于直接叠到深色幻灯片或后期排版里。
    transparent: bool = False
    # 本图的渲染选项。语言在复现文件中独立保存，绝不混入共享尺寸偏好
    # 或增加旧 publication.output 回读校验要求的字段。
    language: Optional[str] = None

    @property
    def effective_language(self) -> str:
        return resolve_language(self.language)

    def resolved_height_mm(self, family: str) -> float:
        if self.height_mm is not None:
            return float(self.height_mm)
        return float(FAMILY_DEFAULT_SIZE_MM.get(family, (89.0, 75.0))[1])

    def size_inches(self, family: str) -> Tuple[float, float]:
        return (
            float(self.width_mm) / 25.4,
            self.resolved_height_mm(family) / 25.4,
        )

    def target_pixels(self, family: str) -> Tuple[int, int]:
        w_in, h_in = self.size_inches(family)
        return round(w_in * int(self.dpi)), round(h_in * int(self.dpi))

    def signature(self, family: str) -> Tuple:
        return (
            round(float(self.width_mm), 3),
            round(self.resolved_height_mm(family), 3),
            int(self.dpi),
            str(self.fmt),
            bool(self.transparent),
            self.effective_language,
        )

    def with_updates(self, **kwargs) -> "OutputOptions":
        return replace(self, **kwargs)

    def to_json(self) -> str:
        return json.dumps(
            {
                "width_mm": float(self.width_mm),
                "height_mm": self.height_mm,
                "dpi": int(self.dpi),
                "fmt": str(self.fmt),
                "transparent": bool(self.transparent),
            }
        )

    @staticmethod
    def from_json(text: str) -> "OutputOptions":
        try:
            payload = json.loads(text)
        except (TypeError, ValueError):
            return OutputOptions()
        if not isinstance(payload, dict):
            return OutputOptions()
        width = payload.get("width_mm", 89.0)
        height = payload.get("height_mm")
        dpi = payload.get("dpi", 600)
        fmt = payload.get("fmt", "png")
        transparent = bool(payload.get("transparent", False))
        try:
            width = float(width)
            height = None if height is None else float(height)
            dpi = int(dpi)
        except (TypeError, ValueError):
            return OutputOptions()
        if not (20.0 <= width <= 300.0):
            width = 89.0
        if height is not None and not (20.0 <= height <= 300.0):
            height = None
        if not (72 <= dpi <= 2400):
            dpi = 600
        if fmt not in OUTPUT_FORMATS:
            fmt = "png"
        return OutputOptions(
            width_mm=width, height_mm=height, dpi=dpi, fmt=fmt,
            transparent=transparent,
        )


# ---------------------------------------------------------------------------
# 样式定义
# ---------------------------------------------------------------------------

# 共用排版默认值（计划 §3.3）：白色画布、7pt 轴名、6pt 刻度/图例、
# 0.6pt 坐标轴、0.8pt 曲线、2pt 主刻度、8pt 粗体面板编号。
_COMMON_PARAMS: Dict[str, Any] = {
    # 字体回退链：拉丁/符号优先 DejaVu Sans，CJK 回退到系统中文字体，
    # 保证中文图例/标题在 PNG 与 PDF（Type 42 嵌入）中不缺字形。
    "font_family": ["DejaVu Sans", "Microsoft YaHei", "SimHei", "sans-serif"],
    "axis_label_size": 7.0,
    "tick_label_size": 6.0,
    "legend_size": 6.0,
    "title_size": 7.0,
    "panel_label_size": 8.0,
    "axes_linewidth": 0.6,
    "curve_linewidth": 0.8,
    "tick_length": 2.0,       # pt
    "tick_width": 0.6,        # pt
    "colorbar_thickness_mm": 2.2,
    "colorbar_gap_mm": 2.5,
    "colorbar_title_size": 7.0,
    "ink_color": "#000000",
    "canvas_color": "#FFFFFF",
}

# 白底曲线身份色：主视图 theme.CURVE_PALETTE 的等序深色替代。
# 索引一一对应，保证同一曲线身份在所有 1D 样式中颜色一致，图例同步；
# 出版色独立于界面主题，避免换肤改变既有科研输出。
PUB_CURVE_PALETTE = [
    "#C2236B",  # 独立出版强调色（不随界面主题变化）
    "#1F77B4",  # 对应 #4CC9F0
    "#B07C00",  # 对应 #F9C74F
    "#4E8542",  # 对应 #90BE6D
    "#D0552B",  # 对应 #F3722C
    "#7A5CFF",  # 对应 #B388FF
    "#2E8C7A",  # 对应 #43AA8B
]
PUB_LINESTYLES = ["-", "--", "-.", ":"]


@dataclass(frozen=True)
class StyleSpec:
    style_id: str
    view_family: str
    name: str            # 卡片名，如 “极简”
    full_name: str       # 完整名，如 “3D · 极简”
    params: Mapping[str, Any] = field(default_factory=dict)

    def param(self, key, default=None):
        return self.params.get(key, _COMMON_PARAMS.get(key, default))


def _style(style_id, family, name, **params):
    merged = dict(_COMMON_PARAMS)
    merged.update(params)
    return StyleSpec(
        style_id=style_id,
        view_family=family,
        name=name,
        full_name=f"{family.upper()} · {name}",
        params=merged,
    )


STYLE_REGISTRY: Dict[str, Dict[str, StyleSpec]] = {
    "3d": {
        "3d_minimal": _style(
            "3d_minimal", "3d", "极简",
            axes_mode="tripod",      # 仅必要轴线（交于同一角的三条轴）
            show_box=False, show_grid=False,
            colorbar_position="right", colorbar_ticks=3, colorbar_outline=False,
            margin_left_mm=10.0, margin_right_mm=16.0,
            margin_top_mm=7.0, margin_bottom_mm=9.0,
        ),
        "3d_boxed": _style(
            "3d_boxed", "3d", "盒框",
            axes_mode="box",         # 细黑完整包围盒
            show_box=True, show_grid=False,
            colorbar_position="right", colorbar_ticks=5, colorbar_outline=True,
            margin_left_mm=10.0, margin_right_mm=16.0,
            margin_top_mm=7.0, margin_bottom_mm=9.0,
        ),
        "3d_horizontal": _style(
            "3d_horizontal", "3d", "横条紧凑",
            axes_mode="tripod",
            show_box=False, show_grid=False,
            colorbar_position="bottom", colorbar_ticks=3, colorbar_outline=False,
            margin_left_mm=10.0, margin_right_mm=8.0,
            margin_top_mm=7.0, margin_bottom_mm=16.0,
        ),
    },
    "2d": {
        "2d_boxed": _style(
            "2d_boxed", "2d", "标准框线",
            frame_mode="box", tick_direction="in",
            colorbar_position="right", colorbar_ticks=5, colorbar_outline=False,
            margin_left_mm=11.0, margin_right_mm=17.0,
            margin_top_mm=8.0, margin_bottom_mm=9.0,
            max_major_ticks=5,
        ),
        "2d_topbar": _style(
            "2d_topbar", "2d", "顶部横条",
            frame_mode="box", tick_direction="in",
            colorbar_position="top", colorbar_ticks=3, colorbar_outline=False,
            margin_left_mm=10.0, margin_right_mm=7.0,
            margin_top_mm=15.0, margin_bottom_mm=8.0,
            max_major_ticks=4,
        ),
        "2d_open": _style(
            "2d_open", "2d", "开放轴线",
            frame_mode="open", tick_direction="out",
            colorbar_position="right", colorbar_ticks=3, colorbar_outline=False,
            margin_left_mm=12.0, margin_right_mm=15.0,
            margin_top_mm=8.0, margin_bottom_mm=10.0,
            max_major_ticks=4,
        ),
    },
    "1d": {
        "1d_open": _style(
            "1d_open", "1d", "简洁开放",
            frame_mode="open", tick_direction="out",
            legend_mode="best",       # 无边框图例放空白区，无合适位置则放图外
            margin_left_mm=12.0, margin_right_mm=7.0,
            margin_top_mm=8.0, margin_bottom_mm=9.0,
            max_major_ticks=5,
        ),
        "1d_boxed": _style(
            "1d_boxed", "1d", "四边框线",
            frame_mode="box", tick_direction="in",
            legend_mode="best",
            margin_left_mm=12.0, margin_right_mm=7.0,
            margin_top_mm=8.0, margin_bottom_mm=9.0,
            max_major_ticks=5,
        ),
        "1d_compact": _style(
            "1d_compact", "1d", "紧凑排版",
            frame_mode="open", tick_direction="out",
            legend_mode="above",      # 图例放上方图外
            margin_left_mm=11.0, margin_right_mm=6.0,
            margin_top_mm=10.0, margin_bottom_mm=8.0,
            max_major_ticks=4,
        ),
    },
}

DEFAULT_STYLE_ID = {"3d": "3d_minimal", "2d": "2d_boxed", "1d": "1d_open"}

# 固定推荐列表，保存字体族名称而非界面显示名称。
ENGLISH_FONTS = (
    ("DejaVu Sans（默认）", "DejaVu Sans"),
    ("Arial", "Arial"),
    ("Times New Roman", "Times New Roman"),
    ("Georgia", "Georgia"),
)
CHINESE_FONTS = (
    ("微软雅黑（默认）", "Microsoft YaHei"),
    ("宋体", "SimSun"),
    ("黑体", "SimHei"),
    ("楷体", "KaiTi"),
)
FONT_DEFAULTS = {"font_english": "DejaVu Sans", "font_chinese": "Microsoft YaHei"}


def publication_font_family(params, overrides):
    """拉丁字形优先使用英文字体，中文逐字形回退至所选中文字体。"""
    if not any(key in overrides for key in FONT_DEFAULTS):
        return list(params.get("font_family", _COMMON_PARAMS["font_family"]))
    families = [overrides.get(key, default) for key, default in FONT_DEFAULTS.items()]
    families.extend(_COMMON_PARAMS["font_family"])
    return list(dict.fromkeys(families))


def styles_for_family(family: str) -> Tuple[StyleSpec, ...]:
    registry = STYLE_REGISTRY.get(family) or {}
    return tuple(registry.values())


def resolve_style(family: str, style_id: Optional[str]) -> StyleSpec:
    """按视图族解析样式；不存在或不属于该族时回退到该族默认样式。"""
    registry = STYLE_REGISTRY.get(family) or {}
    if style_id in registry:
        return registry[style_id]
    return registry[DEFAULT_STYLE_ID[family]]


# ---------------------------------------------------------------------------
# 样式微调（overrides）
# ---------------------------------------------------------------------------

# 各键的合法取值；未列出或取值非法的键在校验时被丢弃。
_OVERRIDE_SCHEMA = {
    "font_english": ("choice", tuple(family for _, family in ENGLISH_FONTS)),
    "font_chinese": ("choice", tuple(family for _, family in CHINESE_FONTS)),
    "colorbar_visible": ("bool", None),
    "colorbar_position": ("choice", ("right", "left", "top", "bottom")),
    "colorbar_tick_mode": ("choice", ("values", "endpoints", "lowhigh", "none")),
    "colorbar_nticks": ("int", (2, 8)),
    "colorbar_outline": ("bool", None),
    # 色带沿长轴的长度占可用空间的百分比（100 = 占满）
    "colorbar_length": ("int", (30, 100)),
    # 色带厚度（毫米）
    "colorbar_thickness": ("float", (0.5, 10.0)),
    # 色带中心在画布上的位置（宽/高的百分比）；缺省时按布局自动居中
    "colorbar_cx": ("float", (0.0, 100.0)),
    "colorbar_cy": ("float", (0.0, 100.0)),
    "frame_mode": ("choice", ("box", "open")),
    "axis_nticks": ("int", (2, 8)),
    "tick_direction": ("choice", ("in", "out")),
    "tick_color": ("choice", ("#000000", "#ffffff")),
    "show_box": ("bool", None),
    "show_grid": ("bool", None),
    "show_orientation": ("bool", None),
    # 方向标中心占整张画布的百分比；X 从左向右，Y 从下向上。
    "orientation_cx": ("float", (0.0, 100.0)),
    "orientation_cy": ("float", (0.0, 100.0)),
    "panel_label": ("str", 8),
    "show_title": ("bool", None),
    # 标题文字：显式给出即为用户命名（空串 = 明确不要标题）；缺省用快照自动标题
    "title_text": ("text", 120),
    # 标题在画布上的边（顶部/底部）与水平对齐（左/居中/右）
    "title_position": ("choice", ("top", "bottom")),
    "title_align": ("choice", ("left", "center", "right")),
    # 标题与相邻内容（坐标框、顶/底色条）之间的距离（毫米）
    "title_gap_mm": ("float", (0.0, 20.0)),
    # 数据体在画面中的大小百分比（100 = 快照取景原样）；仅 3D 族有意义
    "body_size": ("int", (0, 250)),
    # 轴标签文字：显式给出即为用户命名（空串 = 明确不要该轴标签）；缺省用
    # 快照自动标签。2D/1D 族用 xlabel/ylabel 两个键；3D 族按绘制顺序
    # X / Y / E 对应 xlabel / ylabel / zlabel 三个键。
    "xlabel_text": ("text", 40),
    "ylabel_text": ("text", 40),
    "zlabel_text": ("text", 40),   # 仅 3D 族
    # 可拖拽文字的注记中心（画布百分比）
    "title_cx": ("float", (0.0, 100.0)),
    "title_cy": ("float", (0.0, 100.0)),
    "xlabel_cx": ("float", (0.0, 100.0)),
    "xlabel_cy": ("float", (0.0, 100.0)),
    "ylabel_cx": ("float", (0.0, 100.0)),
    "ylabel_cy": ("float", (0.0, 100.0)),
    "zlabel_cx": ("float", (0.0, 100.0)),
    "zlabel_cy": ("float", (0.0, 100.0)),
}

# 标题与相邻内容之间的默认距离（毫米）；与 _OVERRIDE_SCHEMA 的缺省语义一致
TITLE_GAP_DEFAULT_MM = 1.5

DRAGGABLE_TEXT_IDS = ("title", "xlabel", "ylabel", "zlabel")

# 色条相关微调只对有色条的视图族有意义
_COLORBAR_OVERRIDE_KEYS = {
    "colorbar_visible", "colorbar_position", "colorbar_tick_mode",
    "colorbar_nticks", "colorbar_outline", "colorbar_length",
    "colorbar_thickness", "colorbar_cx", "colorbar_cy",
}
_FRAME_OVERRIDE_KEYS = {"frame_mode", "show_box", "show_grid"}


def validate_overrides(family: str, overrides: Optional[Mapping[str, Any]]) -> Dict[str, Any]:
    """过滤非法/不适用键，返回干净的 overrides 字典。"""
    if not isinstance(overrides, Mapping):
        return {}
    clean: Dict[str, Any] = {}
    for key, value in overrides.items():
        schema = _OVERRIDE_SCHEMA.get(key)
        if schema is None:
            continue
        kind, constraint = schema
        if key in ("tick_direction", "tick_color") and family != "2d":
            continue
        if key in _COLORBAR_OVERRIDE_KEYS and family == "1d":
            continue  # 1D 通常没有色条
        if key == "frame_mode" and family == "3d":
            continue
        if key in ("show_box", "show_grid", "show_orientation",
                   "orientation_cx", "orientation_cy") and family != "3d":
            continue
        if key == "body_size" and family != "3d":
            continue
        if key in ("zlabel_text", "zlabel_cx", "zlabel_cy") and family != "3d":
            continue  # 第三条轴名只存在于 3D 视图
        if kind == "bool":
            clean[key] = bool(value)
        elif kind == "choice":
            if value in constraint:
                clean[key] = str(value)
        elif kind == "int":
            try:
                ivalue = int(value)
            except (TypeError, ValueError):
                continue
            low, high = constraint
            clean[key] = max(low, min(high, ivalue))
        elif kind == "float":
            try:
                fvalue = float(value)
            except (TypeError, ValueError):
                continue
            low, high = constraint
            clean[key] = round(max(low, min(high, fvalue)), 2)
        elif kind == "str":
            text = str(value).strip()[: int(constraint)]
            if text:
                clean[key] = text
        elif kind == "text":
            # 与 "str" 的区别：空串是合法且必须保留的取值——它表示用户
            # 显式清空了标题（覆盖存在 = 不显示），不能与"未设置（用自动
            # 标题）"混为一谈。标题是单行文字，换行折叠为空格。
            text = str(value).replace("\r", " ").replace("\n", " ").strip()
            clean[key] = text[: int(constraint)]
    return clean


def overrides_signature(overrides: Mapping[str, Any]) -> Tuple:
    return tuple(sorted((str(k), repr(v)) for k, v in overrides.items()))


# ---------------------------------------------------------------------------
# 坐标来源与单位：诚实的轴标签
# ---------------------------------------------------------------------------

# ``axis_label`` 的实现已下沉到 ``bandscope.core.axis_units``（零 Qt、且不让 core 反向依赖
# exporting）；这里只做同名重导出，旧的导入路径与行为保持不变。


def intensity_label_for(normalized: bool = False, *, derivative: bool = False) -> str:
    """色条/纵轴的强度标签：区分真实归一化、导数与未标定强度。

    页型差异由调用方/页型提供者以 ``derivative`` 声明，共享纯库不再按业务页型
    字面量分派。
    """
    if normalized:
        return "Normalized intensity"
    if derivative:
        return "-d²I/dE² (a.u.)"
    return "Intensity (a.u.)"


# 轴标签覆盖键，与 auto_axis_labels() 返回的顺序一一对应。
# 3D 族的三项按绘制顺序是 X / Y / E，即 zlabel_text 是 E 轴的名字；
# non-3d 族只用得到前两项（zlabel_text 在校验时被丢弃）。
AXIS_LABEL_OVERRIDE_KEYS = ("xlabel_text", "ylabel_text", "zlabel_text")


def auto_axis_labels(snapshot) -> Tuple[str, ...]:
    """快照自带的轴标签，按绘制顺序。

    3D 视图是三条轴名（X / Y / E，与 _draw_3d_axes 的绘制顺序一致），
    其余视图族是横轴 / 纵轴两条。
    """
    payload = getattr(snapshot, "payload", None) or {}
    if getattr(snapshot, "view_family", None) == "3d":
        titles = [str(title or "") for title in (payload.get("axis_titles") or ())]
        titles += [""] * (3 - len(titles))
        return tuple(titles[:3])
    return (str(payload.get("xlabel") or ""), str(payload.get("ylabel") or ""))


def resolve_axis_labels(snapshot, overrides: Optional[Mapping[str, Any]]) -> Tuple[str, ...]:
    """图片上实际要画的轴标签。

    - 覆盖里显式给出（含空串）→ 用用户的文字，空串即不画该轴标签；
    - 缺省 → 用快照自动标签。

    与标题 _resolve_title 同一套语义：空串是合法覆盖，必须与"未设置"
    区分开，否则用户没法把某个轴名腾空交给后期排版软件去加。
    """
    if not isinstance(overrides, Mapping):
        overrides = {}
    labels = []
    for key, auto in zip(AXIS_LABEL_OVERRIDE_KEYS, auto_axis_labels(snapshot)):
        if key in overrides:
            labels.append(str(overrides.get(key) or "").strip())
        else:
            labels.append(auto)
    return tuple(labels)


# ---------------------------------------------------------------------------
# 偏好持久化（QSettings）
# ---------------------------------------------------------------------------


def load_style_id(settings, family: str) -> Optional[str]:
    if family not in STYLE_REGISTRY:
        return None
    value = settings.value(f"{SETTINGS_PREFIX}/{family}/style_id", None, type=str)
    return value or None


def save_style_id(settings, family: str, style_id: str) -> None:
    settings.setValue(f"{SETTINGS_PREFIX}/{family}/style_id", str(style_id))


def load_overrides(settings, family: str, style_id: str) -> Dict[str, Any]:
    raw = settings.value(
        f"{SETTINGS_PREFIX}/{family}/overrides/{style_id}", "", type=str
    )
    if not raw:
        return {}
    try:
        payload = json.loads(raw)
    except (TypeError, ValueError):
        return {}
    return validate_overrides(family, payload)


def save_overrides(settings, family: str, style_id: str, overrides: Mapping[str, Any]) -> None:
    clean = validate_overrides(family, overrides)
    settings.setValue(
        f"{SETTINGS_PREFIX}/{family}/overrides/{style_id}", json.dumps(clean)
    )


def load_output_options(settings) -> OutputOptions:
    raw = settings.value(f"{SETTINGS_PREFIX}/output", "", type=str)
    return OutputOptions.from_json(raw) if raw else OutputOptions()


def save_output_options(settings, options: OutputOptions) -> None:
    settings.setValue(f"{SETTINGS_PREFIX}/output", options.to_json())


# ---------------------------------------------------------------------------
# 快照契约（plan v2 §6.1）
# ---------------------------------------------------------------------------


@dataclass
class PublicationSnapshot:
    """冻结的科学状态。只包含已解析数组与值类型，禁止持有活动
    Figure/Axes/Plotter/camera/actor/mapper 等可变场景对象。

    payload 按视图族组织：
    - 3d: volume, data_bounds, full_shape, spacing, clip_render_bounds,
          include_zero, opacity_mode, show_axes, viewport_aspect,
          level_info, intensity_label, axis_titles
    - 2d: image（保留原始索引方向，仅按需应用 E 翻转）, extent, aspect（绘制比例
          给出的数值宽高比；缺省表示铺满画布）, title, xlabel,
          ylabel, level_info, intensity_label
    - path_slice: path_segments{k, rgba}、energy、node_k/node_names、
      标注开关与可选共享色条；始终冻结完整路径而非当前滚动视口。
    - 2d/3d 可选 enhancement：冻结的独立 color/alpha 通道、背景色阶、区域范围与编号。
      区域范围与编号只作为快照元数据；出版图片不绘制区域裁剪框、编号/图例或区域色带。
    - 1d: curve{x,y,label}, title, xlabel, ylabel
    - 1d_comparison: curves[{x,y,label}], title, xlabel, ylabel
    - waterfall: energy_axis, curves, k_values, offset_step, title,
                 xlabel, ylabel
    """

    snapshot_id: str
    source_page_id: str
    source_page_title: str
    page_kind: str
    view: str
    view_family: str
    captured_at: str
    cmap_name: str
    levels_params: Tuple[float, float, float]
    locked_range: Optional[Tuple[float, float]]
    coords: Dict[str, Any] = field(default_factory=dict)          # np.ndarray
    coord_sources: Dict[str, str] = field(default_factory=dict)   # 'file'/'index'
    coord_units: Dict[str, Optional[str]] = field(default_factory=dict)
    camera: Dict[str, Any] = field(default_factory=dict)
    payload: Dict[str, Any] = field(default_factory=dict)
    source_desc: str = ""
    home_frame_index: Optional[int] = None
    source_revision: Tuple = ()
    source_session_id: Optional[str] = None
    view_recipe: Optional[Dict[str, Any]] = None
    recipe_error: str = ""
    restored_publication: Mapping[str, Any] = field(default_factory=dict)

    def axis_label(self, axis_key: str) -> str:
        return axis_label(
            axis_key,
            self.coord_sources.get(axis_key, "index"),
            self.coord_units.get(axis_key),
        )
