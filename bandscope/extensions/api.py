# -*- coding: utf-8 -*-
"""官方扩展的最小宿主协议。

这一层是主程序与插件之间**唯一**的约定面，刻意保持窄：

1. **上下文**：当前视图、能量坐标与单位、ROI、扫描帧、显示方向。只读，插件
   从这里读参数即可，不复制整块强度数据。
2. **面板注册**：插件交出一个参数面板，宿主负责挂载、显隐和生命周期。
3. **效果提交**：插件输出与当前能量轴等长的一维倍率向量，宿主负责校验、缓存
   与应用。三维 alpha 由宿主生成，插件不分配三维数组。
4. **状态与刷新**：宿主按页面保存插件参数，插件请求刷新，宿主处理节流与导出
   快照。
5. **入场叠加层**：体数据就绪时宿主抽样目标体素交给插件，插件按进度交回纯
   数据点集与每粒子落位进度，宿主校验后渲染，并在粒子落位时逐体素点亮真实
   体素。

插件不得访问 ``My3DAnalyzer`` 的私有字段、不直接操作 VTK，也不改写强度数组：
渲染、色条、导出数值都由宿主按自己的路径产生。

本模块不导入 Qt / VTK，方便在没有图形环境时单独测试协议本身。
"""
from __future__ import annotations

import abc
import concurrent.futures
import copy
import hashlib
import json
import re
import threading
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, Mapping, Optional, Sequence, Tuple

import numpy as np

#: 版本与能力的判定规则统一放在 ``compat``：安装、加载、构建脚本、官方目录和
#: 升级评估共用同一组纯函数。这里重导出协议常量，插件与新代码仍从本模块引用。
from bandscope.extensions.compat import (  # noqa: F401
    ANALYSIS_CAPABILITIES,
    API_VERSION,
    AXIS_SLICE_CAPABILITIES,
    CAPABILITY_ANALYSIS_TASK,
    CAPABILITY_HOST_AXIS_SLICES,
    CAPABILITY_DATA_SNAPSHOT_2D,
    CAPABILITY_INTEGRATION_ACTION,
    CAPABILITY_DERIVED_RESULT,
    CAPABILITY_OPACITY_MULTIPLIER,
    CAPABILITY_PLUGIN_SETTINGS,
    CAPABILITY_RESULT_CURVE_1D,
    CAPABILITY_VOLUME_INTRO_OVERLAY,
    CAPABILITY_VOLUME_MIGRATION_OVERLAY,
    CAPABILITY_VOLUME_TRANSITION_OVERLAY,
    DERIVED_CAPABILITIES,
    INTRO_CAPABILITIES,
    MIGRATION_CAPABILITIES,
    MIGRATION_KINDS,
    SUPPORTED_API_VERSIONS,
    SUPPORTED_CAPABILITIES,
    TRANSITION_CAPABILITIES,
    TRANSITION_KIND_ENTER,
    TRANSITION_KIND_EXIT,
    TRANSITION_KIND_MIGRATE_IN,
    TRANSITION_KIND_MIGRATE_OUT,
    TRANSITION_KINDS,
    evaluate_compatibility,
    parse_requires_app,
)

#: 清单必填字段。
REQUIRED_MANIFEST_FIELDS = (
    "id",
    "name",
    "version",
    "api_version",
    "requires_app",
    "entry_point",
    "capabilities",
)

#: 插件 id 允许的字符：与目录名、注册表键共用，避免任何路径解释空间。
_ID_ALLOWED = set("abcdefghijklmnopqrstuvwxyz0123456789_")

#: 版本号允许的字符。版本号同样会拼进安装路径，必须排除路径分隔符、盘符和
#: `..`，否则一个构造过的清单就能让安装器删掉扩展根目录之外的任何路径。
_VERSION_ALLOWED = set("0123456789abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ._-")


class PluginError(Exception):
    """插件安装、加载或运行期的可展示错误。"""


class PluginCompatibilityError(PluginError):
    """清单声明的主程序或接口版本与当前不符。"""


def normalize_plugin_id(value: str) -> str:
    text = str(value or "").strip().lower()
    if not text or any(char not in _ID_ALLOWED for char in text):
        raise PluginError(
            "插件 id 只能由小写字母、数字和下划线组成，且不能为空。"
        )
    return text


def normalize_plugin_version(value: str) -> str:
    """校验版本号可以安全地当作单层目录名使用。

    版本号来自包内清单，却会直接参与 ``installed/<id>/<version>`` 的路径拼接、
    并且旧版本目录会被递归删除。任何路径分隔符、盘符、``..`` 或前导点都必须在
    这里挡掉，不能等路径传下去再判断。
    """
    text = str(value or "").strip()
    if not text or any(char not in _VERSION_ALLOWED for char in text):
        raise PluginError("插件版本号含有不允许的字符（只允许字母、数字、点、下划线和连字符）。")
    if text.startswith(".") or ".." in text:
        raise PluginError("插件版本号不能以点开头，也不能包含 `..`。")
    return text


def resolve_api_version(value) -> Optional[int]:
    """插件声明与路径无关的整数接口版本；非法输入返回 None。"""
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


@dataclass(frozen=True)
class PluginManifest:
    """``plugin.json`` 的解析结果。"""

    plugin_id: str
    name: str
    version: str
    api_version: int
    requires_app: str
    entry_module: str
    entry_object: str
    capabilities: Tuple[str, ...] = ()
    description: str = ""
    author: str = ""

    @classmethod
    def from_mapping(cls, payload: Mapping[str, Any]) -> "PluginManifest":
        missing = [key for key in REQUIRED_MANIFEST_FIELDS if not payload.get(key)]
        if missing:
            raise PluginError(f"插件清单缺少字段：{', '.join(missing)}")

        raw_id = normalize_plugin_id(payload["id"])
        try:
            api_version = int(payload["api_version"])
        except (TypeError, ValueError) as exc:
            raise PluginError("api_version 必须是整数。") from exc

        entry = str(payload["entry_point"])
        if ":" not in entry:
            raise PluginError("entry_point 必须是 `模块:对象` 形式。")
        module_name, _, object_name = entry.partition(":")
        module_name = module_name.strip()
        object_name = object_name.strip()
        if not module_name or not object_name:
            raise PluginError("entry_point 必须是 `模块:对象` 形式。")
        if any(char not in _ID_ALLOWED | {"."} for char in module_name):
            raise PluginError("entry_point 的模块名只能包含小写字母、数字、下划线和点。")

        capabilities = payload["capabilities"]
        if isinstance(capabilities, str):
            capabilities = [capabilities]
        if not isinstance(capabilities, (list, tuple)) or not capabilities:
            raise PluginError("capabilities 必须是非空列表。")

        return cls(
            plugin_id=raw_id,
            name=str(payload["name"]),
            version=normalize_plugin_version(payload["version"]),
            api_version=api_version,
            requires_app=str(payload["requires_app"]),
            entry_module=module_name,
            entry_object=object_name,
            capabilities=tuple(str(item) for item in capabilities),
            description=str(payload.get("description") or ""),
            author=str(payload.get("author") or ""),
        )

    def check_compatibility(
        self,
        app_version: str,
        *,
        supported_apis=SUPPORTED_API_VERSIONS,
        supported_capabilities=SUPPORTED_CAPABILITIES,
    ):
        """加载插件代码之前必须通过的检查。

        结论与原因来自 ``compat.evaluate_compatibility``，与安装事务、构建脚本、
        官方目录和升级评估完全相同；这里只负责把失败翻译成可展示的异常。
        """
        verdict = evaluate_compatibility(
            name=self.name,
            requires_app=self.requires_app,
            api_version=self.api_version,
            capabilities=self.capabilities,
            app_version=app_version,
            supported_apis=supported_apis,
            supported_capabilities=supported_capabilities,
        )
        if not verdict.ok:
            raise PluginCompatibilityError(verdict.reason)


#: 坐标来源取值，与 ``analyzer_core`` 的 ``coord_sources`` 一致。
SOURCE_FILE = "file"
SOURCE_INDEX = "index"

#: 有坐标数组但缺单位元数据时的显示名：不猜单位，也不假装是索引。
UNIT_TEXT_NO_METADATA = "坐标值"
UNIT_TEXT_INDEX = "index"


@dataclass(frozen=True)
class EnergyAxisSpec:
    """插件看到的能量轴。

    坐标已经是**当前显示方向**（E 翻转开关生效后的顺序），插件按此解释峰位；
    换算到体素由宿主负责，插件不额外翻转数据。

    单位只如实转述：文件提供了坐标数组且带单位元数据时才显示该单位；只有坐标
    没有单位时显示「坐标值」；索引回退时显示 index。绝不自动标成 eV。
    """

    values: np.ndarray
    unit: Optional[str] = None
    source: str = SOURCE_INDEX
    roi_range: Tuple[float, float] = (0.0, 0.0)
    full_range: Tuple[float, float] = (0.0, 0.0)

    @property
    def has_coordinates(self) -> bool:
        return self.source == SOURCE_FILE

    @property
    def display_unit(self) -> str:
        if not self.has_coordinates:
            return UNIT_TEXT_INDEX
        unit = (self.unit or "").strip()
        return unit or UNIT_TEXT_NO_METADATA

    @property
    def label(self) -> str:
        return f"E ({self.display_unit})"

    def sample_spacing(self) -> float:
        """相邻采样点的中位间距，用于给出可修改的厚度初值建议。"""
        values = np.asarray(self.values, dtype=np.float64).reshape(-1)
        if values.size < 2:
            return 0.0
        diffs = np.abs(np.diff(values))
        diffs = diffs[np.isfinite(diffs) & (diffs > 0)]
        return float(np.median(diffs)) if diffs.size else 0.0


def align_multiplier_to_voxels(multiplier, *, flipped, e_bounds, stride=1):
    """把插件给出的倍率对齐到渲染用的体素索引。

    - ``flipped``：传入的倍率是否按**显示方向**排列（需要倒回体素顺序）。
      宿主现在给插件的是原始能量轴，E 轴翻转只镜像画面，所以宿主传 False；
      这个参数保留给仍按显示方向提供倍率的旧调用方。
    - ``e_bounds``：compact ROI 在**原始体素域**的 ``(起, 止)`` 闭区间；权重按
      绝对范围截取，不因 ROI 缩小而重新拉伸。
    - ``stride``：预览降采样的步长；数据与权重必须用同一组索引。步长从体素 0
      起算，与渲染路径的 ``data[::stride, ::stride, ::stride]`` 一致。

    ``e_bounds`` 与 ``stride`` **不能同时给出**：那会同时存在“先截 ROI 再降采样”
    和“先降采样再截 ROI”两种索引约定，与其猜一个不如直接报错。当前渲染路径只在
    ``data_bounds is None`` 时降采样，两者天然互斥。

    返回 None 表示没有可用的倍率；调用方应走原有渲染路径。
    """
    if multiplier is None:
        return None
    values = np.asarray(multiplier, dtype=np.float64).reshape(-1)
    if values.size == 0:
        return None
    step = int(stride)
    if e_bounds is not None and step > 1:
        raise ValueError(
            "能量 ROI 范围与预览降采样不能同时使用：两者会给出不同的索引约定。"
        )
    if flipped:
        values = values[::-1]
    if e_bounds is not None:
        start, stop = int(e_bounds[0]), int(e_bounds[1])
        if start < 0 or stop < start or stop >= values.size:
            raise ValueError(
                f"能量 ROI 范围 {(start, stop)} 超出倍率长度 {values.size}。"
            )
        values = values[start : stop + 1]
    if step > 1:
        values = values[::step]
    return np.ascontiguousarray(values)


@dataclass(frozen=True)
class ScanAxisSpec:
    values: np.ndarray
    scan_type: str = "time"
    name: str = "时间"
    unit: str = ""
    source: str = SOURCE_INDEX
    frame_index: Optional[int] = None
    value: Optional[float] = None
    interval: Optional[Tuple[float, float]] = None

    @property
    def label(self) -> str:
        if self.source == SOURCE_INDEX:
            return f"{self.name} (index)"
        return f"{self.name} ({self.unit})" if self.unit else self.name

    @property
    def scan_range(self) -> Optional[Tuple[float, float]]:
        return self.interval


@dataclass(frozen=True)
class PluginContext:
    """插件在每个渲染周期看到的只读上下文快照。"""

    page_id: str = ""
    page_title: str = ""
    view: str = ""
    energy: Optional[EnergyAxisSpec] = None
    frame_index: Optional[int] = None
    frame_label: str = ""
    display_e_flip: bool = False
    roi_label: str = ""
    scan_axis: Optional[ScanAxisSpec] = None

    @property
    def scan_type(self) -> Optional[str]:
        return self.scan_axis.scan_type if self.scan_axis is not None else None

    @property
    def scan_name(self) -> Optional[str]:
        return self.scan_axis.name if self.scan_axis is not None else None

    @property
    def scan_unit(self) -> Optional[str]:
        return self.scan_axis.unit if self.scan_axis is not None else None

    @property
    def scan_value(self) -> Optional[float]:
        return self.scan_axis.value if self.scan_axis is not None else None

    @property
    def scan_range(self) -> Optional[Tuple[float, float]]:
        return self.scan_axis.interval if self.scan_axis is not None else None

    @property
    def renders_volume(self) -> bool:
        return self.view == "3d"

    def energy_in_range(self, value: float) -> bool:
        if self.energy is None:
            return False
        low, high = self.energy.roi_range
        return min(low, high) <= float(value) <= max(low, high)


class PluginHost(abc.ABC):
    """宿主提供给插件的能力。实现由主程序提供。"""

    api_version = API_VERSION

    @abc.abstractmethod
    def context(self) -> PluginContext:
        """当前渲染周期的上下文快照。"""

    @abc.abstractmethod
    def request_refresh(self, *, immediate: bool = False) -> None:
        """请求重绘 3D 视图；宿主负责节流、失效与导出快照。"""

    @abc.abstractmethod
    def notify(self, message: str, *, level: str = "info") -> None:
        """向用户提示一条与插件有关的信息。"""


class Plugin(abc.ABC):
    """扩展实现的接口。

    宿主只依赖下面这几个方法；面板是普通 ``QWidget``，由宿主挂载和显隐。
    """

    #: 由加载器写入，等于清单里的 id。
    plugin_id: str = ""
    manifest: Optional[PluginManifest] = None

    @abc.abstractmethod
    def create_panel(self, host: PluginHost):
        """创建参数面板（QWidget）。每个页面一份，不得缓存控件实例。"""

    def on_context_changed(self, context: PluginContext) -> None:
        """上下文变化（视图切换、ROI、帧、数据）时调用。"""

    def opacity_multiplier(self, context: PluginContext) -> Optional[Sequence[float]]:
        """与 ``context.energy.values`` 等长的一维非负倍率；None 表示不参与。"""
        return None

    def export_state(self) -> Dict[str, Any]:
        """参数快照，用于按页面保存与预设导入导出。"""
        return {}

    def restore_state(self, state: Mapping[str, Any]) -> None:
        """恢复参数快照；实现必须容忍缺失与多余的字段。"""

    def on_analysis_finished(self, handle, status: str, detail: str = "") -> None:
        """分析任务结束（成功 / 失败 / 取消）后的通知。

        默认什么都不做——v1 插件不会因为这个钩子被迫实现新方法。需要恢复按钮
        状态或提示用户的 v2 插件在这里处理，``status`` 取 ``succeeded``、
        ``failed``、``cancelled``。
        """

    # -- API 3：集成动作与派生结果（默认空实现） ---------------------------
    def integration_actions(self) -> Sequence["IntegrationAction"]:
        """向视图右键的「处理分析」菜单注册动作；默认不注册。

        只对声明了派生能力（``DERIVED_CAPABILITIES``）的插件生效。宿主以
        ``插件 ID:动作 ID`` 稳定分派，动作 ID 必须跨版本稳定。
        """
        return ()

    def compute_derived_result(self, source: "DerivedInput2D") -> "DerivedWaterfallResult":
        """冻结来源 → 派生结果；采样、归一化、参数校验与自动标题都在这里完成。

        失败时抛 ``ValueError``（消息可直接展示）或 :class:`PluginError`；宿主
        会先验证结果再提交页面状态。默认实现视为「未提供派生计算」。
        """
        raise PluginError(
            f"插件 {self.plugin_id or '（未命名）'} 未实现派生计算。"
        )

    def create_settings_panel(self, host):
        """创建插件设置界面（``QWidget``）；返回 None 表示不提供设置。

        面板挂在插件管理里该插件条目后的「设置」入口弹出的对话框中，用宿主句柄
        读写默认值；控件生命周期由宿主管理，插件不得缓存控件实例。
        """
        return None

    def export_settings(self) -> Mapping[str, Any]:
        """当前设置状态；「保存为新建默认值」与「应用到当前结果页」都用它。"""
        return {}

    def restore_settings(self, state: Mapping[str, Any]) -> None:
        """恢复设置状态；实现必须容忍缺失与多余字段。"""

    def reset_for_new_data(self) -> None:
        """加载新数据文件时清空与旧数据绑定的峰位。"""

    def release(self) -> None:
        """页面关闭或插件卸载时释放资源。"""

    # -- API 5：体数据入场叠加层（默认不参与） ---------------------------
    def volume_intro_point_count(self) -> int:
        """希望宿主抽样多少个目标体素；0 表示不参与入场效果。

        宿主按 :data:`MIN_INTRO_POINTS` ~ :data:`MAX_INTRO_POINTS` 裁剪。
        """
        return 0

    def volume_intro_duration(self) -> float:
        """入场动画时长（秒）；宿主按允许区间裁剪。"""
        return 0.0

    def on_volume_intro_started(self, source: "VolumeIntroSource") -> None:
        """体数据就绪、宿主即将开始播放时调用一次。

        在这里按 ``source`` 准备自己的粒子状态；宿主随后按进度调用
        :meth:`volume_intro_frame`。
        """

    def volume_intro_frame(self, source: "VolumeIntroSource", progress: float):
        """按进度交回一帧点集；返回 None 表示立即结束本次入场。

        ``progress`` 由宿主时钟给出，取值 0~1（0 = 刚出现，1 = 播放结束）。
        实现应当是 ``(source, progress)`` 的纯函数：同一进度重复调用得到同一
        帧，这样没有 Qt / VTK 的环境也能单独验收。
        """
        return None

    def on_volume_intro_finished(
        self, source: "VolumeIntroSource", *, completed: bool
    ) -> None:
        """本次入场结束时调用一次；``completed`` 为假表示被跳过、取消或出错。"""

    # -- API 5：体数据过渡叠加层（默认不参与） -------------------------
    def volume_transition_point_count(self, kind: str) -> int:
        """希望宿主为 ``kind`` 方向抽样多少个目标体素；0 表示不参与该方向。

        ``kind`` 取 :data:`TRANSITION_KINDS` 之一；宿主按
        :data:`MIN_INTRO_POINTS` ~ :data:`MAX_INTRO_POINTS` 裁剪。
        """
        return 0

    def volume_transition_duration(self, kind: str) -> float:
        """``kind`` 方向的过渡动画时长（秒）；宿主按允许区间裁剪。"""
        return 0.0

    def on_volume_transition_started(self, source: "VolumeIntroSource") -> None:
        """宿主即将播放一次过渡时调用一次；在这里按 ``source`` 准备粒子状态。

        ``source.kind`` 给出方向：``"exit"`` 的目标是即将离开画面的体素，``"enter"``
        的目标是即将被点亮的新体素。宿主随后按进度调用
        :meth:`volume_transition_frame`。
        """

    def volume_transition_frame(self, source: "VolumeIntroSource", progress: float):
        """按进度交回一帧点集；返回 None 表示立即结束本次过渡。

        ``progress`` 由宿主时钟给出，取值 0~1；实现应当是 ``(source, progress)`` 的
        纯函数。``"exit"`` 方向宿主不使用 ``landing``，但该字段仍必填（校验要求）；
        ``"enter"`` 方向的 ``landing`` 与入场同义。``alpha`` 可选：给出时宿主按逐点
        不透明度乘进颜色。
        """
        return None

    def on_volume_transition_finished(
        self, source: "VolumeIntroSource", *, completed: bool
    ) -> None:
        """本次过渡结束时调用一次；``completed`` 为假表示被跳过、取消或出错。"""

    # -- API 5：双视图定向迁移叠加层（默认不参与） -----------------------
    def volume_migration_point_count(self) -> int:
        """希望宿主为双视图迁移抽样多少个保留体素；0 表示不参与迁移。

        宿主按 :data:`MIN_INTRO_POINTS` ~ :data:`MAX_INTRO_POINTS` 裁剪。迁移只在
        平铺多视图下由宿主发起，未声明 ``volume_migration_overlay`` 能力的插件不会
        收到这些钩子。
        """
        return 0

    def volume_migration_duration(self) -> float:
        """双端迁移（流出 + 涌入 + 来源视图长回）的时间轴时长（秒）；宿主裁剪到 0.4~5.0。"""
        return 0.0

    def on_volume_migration_started(self, source: "VolumeIntroSource") -> None:
        """宿主即将播放一段双视图迁移时，对每一端各调用一次；在这里准备粒子状态。

        ``source.kind`` 取 :data:`MIGRATION_KINDS` 之一；同一段迁移的流出端与涌入端
        会给出不同的 ``source_token``（分别属于来源视图与目标视图），插件必须让两份
        状态同时存活，不能像单槽那样互相覆盖。
        """

    def volume_migration_frame(self, source: "VolumeIntroSource", progress: float):
        """按全局进度交回该端的一帧点集；返回 None 表示立即结束这一端。

        ``progress`` 是整段迁移的全局进度（0~1），不是本端窗口内的局部进度；插件
        用 ``source.flow_phase`` 把全局进度换算成自己的时间窗口。实现应当是
        ``(source, progress)`` 的纯函数。
        """
        return None

    def on_volume_migration_finished(
        self, source: "VolumeIntroSource", *, completed: bool
    ) -> None:
        """本端迁移结束时调用一次；``completed`` 为假表示被取消、打断或出错。"""

    # -- API 6：可调用动作与数值任务（默认不声明动作） ---------------------
    def numeric_actions(self) -> Sequence["PluginAction"]:
        """插件公开的数值动作声明；宿主校验后用于列表、描述与分派。"""
        return ()

    def compute_numeric_action(self, action_id, inputs, params, cancel, progress):
        """执行一个已声明动作的纯数值计算入口。

        ``action_id`` 是插件自己声明的局部动作 ID（不含 ``plugin:`` 前缀）；
        ``inputs`` 是按声明顺序给出的 :class:`NumericInput` 元组；``params`` 是
        宿主按声明校验并补齐默认值后的纯数据字典；``cancel`` 是 :class:`CancelToken`；
        ``progress`` 是 ``progress(fraction, message="")`` 可调用对象。返回值必须
        与动作声明的 ``output`` 一致。
        """
        raise NotImplementedError("该插件没有实现 compute_numeric_action。")


@dataclass
class PluginRecord:
    """登记表里一条已安装插件的状态：期望配置 + 本会话运行状态。

    期望配置（``version`` / ``path`` / ``digest`` / ``enabled`` / ``pending_removal``
    等）来自登记表，可能已经指向“下次启动”的目标；``running`` 与 ``instance``
    只描述当前会话。用户启停或卸载时**只改期望配置**，当前效果保持到重启。
    """

    plugin_id: str
    version: str = ""
    path: str = ""
    enabled: bool = True
    manifest: Optional[PluginManifest] = None
    load_error: str = ""
    instance: Optional[Plugin] = None
    #: 已记录卸载请求，下次启动时删除。
    pending_removal: bool = False
    extra: Dict[str, Any] = field(default_factory=dict)

    # -- 期望配置（登记表 schema v2） ----------------------------------
    #: 期望内容的摘要与路径（``path`` 相对扩展根）。
    digest: str = ""
    last_good_version: str = ""
    last_good_digest: str = ""
    previous_good_version: str = ""
    previous_good_digest: str = ""
    #: 已登记“恢复上一版本”，重启时执行。
    restore_pending: bool = False
    #: 上次加载失败且尚未重试的候选。
    failed_candidate: Optional[Dict[str, Any]] = None
    source: Dict[str, Any] = field(default_factory=dict)
    #: 最近一次操作错误（例如卸载删除失败）的摘要。
    last_operation_error: str = ""
    #: 登记记录无法确认时的原因；非空即只读，不加载也不允许修改。
    unconfirmed_reason: str = ""

    # -- 本会话运行状态 ------------------------------------------------
    running: bool = False
    running_version: str = ""
    #: 加载时登记表的配置修订与内容摘要，供健康回报核对。
    started_revision: int = -1
    started_digest: str = ""
    #: 开发记录只在本窗口生效，path 留空，源码目录不写入登记表。
    origin: str = "installed"
    source_dir: str = ""

    @property
    def ready(self) -> bool:
        return self.running and self.instance is not None


# ---------------------------------------------------------------------------
# 分析插件（API 2）
# ---------------------------------------------------------------------------

#: 分析任务队列上限：一个工作线程、最多四个排队任务。
MAX_ANALYSIS_QUEUE = 4

#: 二维快照的数组顺序固定为 ``[x, y]``：第一维沿 x 轴，第二维沿 y 轴。
ANALYSIS_ARRAY_ORDER = "[x, y]"


class AnalysisUnavailable(PluginError):
    """当前状态不满足分析的前置条件。

    消息直接面向用户：预览中、计算未完成、当前不是二维结果页、带擦除区域的
    裁空状态都属于这一类，逐条说明为什么现在不能分析。
    """


class AnalysisCancelled(Exception):
    """分析任务已被取消；插件在检查点抛出它即可立即退出。"""


class AnalysisBusy(Exception):
    """该插件已有未结束的任务，或队列已满。

    这是**预期内**的状态，不是错误：宿主已经向用户提示了忙碌原因，插件可以
    直接忽略（正式接口返回 None，不抛给插件）。
    """


class AnalysisResultError(PluginError):
    """插件交回的结果不符合契约（长度不等、含无穷值等）。"""


@dataclass(frozen=True)
class AnalysisInput2D:
    """一次二维数值结果的只读快照。

    数组顺序统一为 ``[x, y]``，``x`` / ``y`` 与对应维度**等长**并保留输入方向
    （与页面上看到的一致，不做翻转）。``data`` 与坐标数组都是任务独占的只读
    缓冲区：插件改不动它们，也不需要复制一份来保护原始数据。

    单位只如实转述：没有单位元数据时保持空串，界面与结果里显示为 index 或
    坐标值，绝不自动补成 ``eV`` / ``Å⁻¹``。时间轴例外：来源没声明单位时宿主
    按 fs 填入（``bandscope.core.axis_units`` 的实验室约定）。
    """

    plugin_id: str
    page_id: str
    page_title: str
    snapshot_id: str
    data_generation: int
    data: np.ndarray
    x: np.ndarray
    y: np.ndarray
    x_label: str = "x"
    x_unit: str = ""
    y_label: str = "y"
    y_unit: str = ""
    title: str = ""
    frame_index: Optional[int] = None
    frame_label: str = ""
    roi_label: str = ""
    scope_id: str = "full"
    source: Mapping[str, Any] = field(default_factory=dict)
    scan_axis: Optional[ScanAxisSpec] = None

    @property
    def shape(self) -> Tuple[int, int]:
        return (int(self.data.shape[0]), int(self.data.shape[1]))

    def x_axis_label(self) -> str:
        return _axis_label(self.x_label, self.x_unit)

    def y_axis_label(self) -> str:
        return _axis_label(self.y_label, self.y_unit)

    def describe(self) -> str:
        """一行可读的来源说明，直接进结果页与日志。"""
        parts = [self.title or self.page_title or self.page_id, f"{self.shape[0]}×{self.shape[1]}"]
        if self.frame_label:
            parts.append(self.frame_label)
        if self.roi_label:
            parts.append(self.roi_label)
        return " · ".join(part for part in parts if part)


def _axis_label(name: str, unit: str) -> str:
    label = str(name or "").strip() or "index"
    unit = str(unit or "").strip()
    return f"{label} ({unit})" if unit else label


@dataclass(frozen=True)
class AnalysisCurve1D:
    """插件交回的一维结果：宿主负责建页、展示与导出。

    ``params`` 必须是可序列化的普通数据（数字、字符串、列表、字典）；它随结果
    一起登记，用于复现和对照，不参与计算。
    """

    x: Sequence[float]
    y: Sequence[float]
    x_label: str = "x"
    x_unit: str = ""
    y_label: str = "Intensity"
    y_unit: str = ""
    title: str = ""
    params: Mapping[str, Any] = field(default_factory=dict)

    def x_axis_label(self) -> str:
        return _axis_label(self.x_label, self.x_unit)

    def y_axis_label(self) -> str:
        return _axis_label(self.y_label, self.y_unit)


@dataclass(frozen=True)
class AnalysisTaskHandle:
    """一次已登记分析任务的句柄。"""

    task_id: str
    plugin_id: str
    page_id: str
    snapshot_id: str
    title: str = ""


@dataclass
class CancelToken:
    """协作取消信号。

    插件在循环里调用 :meth:`raise_if_cancelled`（或读 :attr:`cancelled`）主动退出；
    宿主不会强制终止线程，也不会在窗口销毁后回调控件。
    """

    _event: Any = field(default_factory=threading.Event)

    def cancel(self) -> None:
        self._event.set()

    @property
    def cancelled(self) -> bool:
        return bool(self._event.is_set())

    def raise_if_cancelled(self) -> None:
        if self.cancelled:
            raise AnalysisCancelled("分析任务已取消。")


#: 插件提供的分析工作函数：``(快照, 冻结参数, 取消信号) -> AnalysisCurve1D``。
AnalysisWork = Callable[..., AnalysisCurve1D]


def validate_analysis_curve(curve: AnalysisCurve1D) -> AnalysisCurve1D:
    """校验插件结果并转成宿主拥有的数值缓冲区。

    - 必须是 :class:`AnalysisCurve1D`；
    - x / y 必须是一维、非空且等长；
    - x 必须有限（坐标不能缺测）；
    - y 允许 NaN 表示缺测，但拒绝正负无穷——缺测不能被伪造成 0。
    """
    if not isinstance(curve, AnalysisCurve1D):
        raise AnalysisResultError(
            f"分析结果必须是 AnalysisCurve1D，收到 {type(curve).__name__}。"
        )
    try:
        x = np.asarray(curve.x, dtype=np.float64).reshape(-1)
        y = np.asarray(curve.y, dtype=np.float64).reshape(-1)
    except (TypeError, ValueError) as exc:
        raise AnalysisResultError(f"分析结果不是数值数组：{exc}") from exc
    if x.size == 0 or y.size == 0:
        raise AnalysisResultError("分析结果为空。")
    if x.size != y.size:
        raise AnalysisResultError(
            f"分析结果的 x（{x.size}）与 y（{y.size}）长度不一致。"
        )
    if not np.all(np.isfinite(x)):
        raise AnalysisResultError("分析结果的 x 含缺测或非有限值，坐标必须完整。")
    if np.any(np.isinf(y)):
        raise AnalysisResultError("分析结果的 y 含无穷值；缺测请用 NaN 表示。")
    x = np.array(x, dtype=np.float64, copy=True)
    y = np.array(y, dtype=np.float64, copy=True)
    x.setflags(write=False)
    y.setflags(write=False)
    return AnalysisCurve1D(
        x=x,
        y=y,
        x_label=str(curve.x_label or "x"),
        x_unit=str(curve.x_unit or ""),
        y_label=str(curve.y_label or "Intensity"),
        y_unit=str(curve.y_unit or ""),
        title=str(curve.title or ""),
        params=dict(curve.params or {}),
    )


def read_only_array(values, *, dtype=np.float64) -> np.ndarray:
    """复制成任务独占的只读缓冲区。"""
    array = np.array(values, dtype=dtype, copy=True)
    array.setflags(write=False)
    return array


class PluginHostV2(PluginHost):
    """API 2 宿主：在 v1 的上下文/刷新/提示之外增加分析能力。

    v1 插件拿到的仍是 v1 接口，不会被要求实现这里的方法；声明了分析能力并
    使用 API 2 的插件才需要它。实现由主程序提供，图形操作一律由宿主在主线程完成。
    """

    api_version = 2

    @abc.abstractmethod
    def capture_analysis_input(self) -> AnalysisInput2D:
        """抓取当前二维结果的只读快照。

        不可用时抛 :class:`AnalysisUnavailable`，消息可直接展示给用户。
        """

    @abc.abstractmethod
    def submit_analysis(
        self, work, *, title: str = "", params: Optional[Mapping[str, Any]] = None
    ) -> Optional[AnalysisTaskHandle]:
        """提交一次后台分析；返回句柄。

        返回 ``None`` 表示当前不能提交（该插件上一个任务还没结束，或队列已满），
        原因已经提示给用户。
        """

    @abc.abstractmethod
    def cancel_analysis(self, handle: Optional[AnalysisTaskHandle]) -> None:
        """请求取消；协作取消，未退出前不会启动该插件的下一个任务。"""


# ---------------------------------------------------------------------------
# 派生结果与集成动作（API 3）
# ---------------------------------------------------------------------------
#
# 这一类插件把视图右键「处理分析」菜单中的一项换成宿主托管的派生结果页（当前
# 用于 EDC 瀑布图）：
#
# 1. **注册动作**：插件用 :meth:`Plugin.integration_actions` 报出动作键与展示
#    文本，宿主把它们并入处理分析菜单，以 ``插件 ID:动作 ID`` 稳定分派。
# 2. **空间来源**：用户执行动作时，宿主把当前 X/Y 积分页及其矩形裁剪结果冻结
#    成 :class:`DerivedSource2D`（积分范围、裁剪范围与数据域固定）；时间区间由
#    新派生页独立持有，可在本页继续编辑并重算。
# 3. **插件计算**：宿主把冻结来源还原成只读的 :class:`DerivedInput2D`，调用
#    :meth:`Plugin.compute_derived_result`；采样、归一化、参数校验与自动标题都
#    由插件负责。V3 输入与结果一律使用**原始坐标排列**，E 翻转只由宿主在显示、
#    出版与数值导出的统一出口处理一次。
# 4. **宿主建页展示**：宿主校验结果后建 ``plugin_derived`` 结果页，负责绘图、
#    裁剪、出版与数值导出；插件不建页、不写文件、不碰主窗口。
# 5. **设置与默认值**：插件提供设置界面（:meth:`Plugin.create_settings_panel`），
#    宿主按插件 ID 把默认值存进 QSettings，与逐页参数分离；「应用到当前结果页」
#    先验证计算结果再提交页面状态，失败时保留上次成功结果。

#: 派生结果中的曲线偏移步长默认值，与旧瀑布图行为一致。
DEFAULT_WATERFALL_OFFSET_STEP = 1.2

#: 「处理分析」菜单里插件动作的默认排序权重；内置项按 0/10/20/30/40 排布。
INTEGRATION_ACTION_DEFAULT_ORDER = 50.0


class DerivedSourceUnavailable(PluginError):
    """当前页面不能作为派生来源。

    消息直接面向用户：不是 X/Y 积分页、带擦除区域、裁剪范围内没有有效数据等
    情况都归这里，逐条说明为什么现在不能创建。
    """


class DerivedResultError(PluginError):
    """插件交回的派生结果不符合契约（形状、坐标或采样身份不一致）。"""


@dataclass(frozen=True)
class IntegrationAction:
    """插件注册到视图右键「处理分析」菜单的一个动作。

    ``action_id`` 是稳定键：跨版本保持不变，宿主按 ``插件 ID:动作 ID``
    分派；``label`` 只用于展示，可以随版本改写。
    """

    action_id: str
    label: str
    order: float = INTEGRATION_ACTION_DEFAULT_ORDER

    def key(self, plugin_id: str) -> str:
        return f"{str(plugin_id)}:{self.action_id}"


@dataclass(frozen=True)
class DerivedAxis:
    """一根轴的只读描述（原始坐标排列，不做显示翻转）。

    单位只如实转述：没有单位元数据时保持空串，``display_unit`` 依次回退到
    「坐标值」与 ``index``，绝不自动补成 ``eV`` / ``Å⁻¹``。时间轴例外：来源
    没声明单位时宿主按 fs 填入（``bandscope.core.axis_units`` 的实验室约定）。
    """

    key: str
    label: str
    values: np.ndarray
    unit: str = ""
    source: str = SOURCE_INDEX

    @property
    def has_coordinates(self) -> bool:
        return self.source == SOURCE_FILE

    @property
    def display_unit(self) -> str:
        if not self.has_coordinates:
            return UNIT_TEXT_INDEX
        unit = str(self.unit or "").strip()
        return unit or UNIT_TEXT_NO_METADATA

    @property
    def axis_label(self) -> str:
        return f"{str(self.label)} ({self.display_unit})"

    def sample_spacing(self) -> float:
        """相邻采样点的中位间距；不足以计算时返回 0.0。"""
        values = np.asarray(self.values, dtype=np.float64).reshape(-1)
        if values.size < 2:
            return 0.0
        diffs = np.abs(np.diff(values))
        diffs = diffs[np.isfinite(diffs) & (diffs > 1e-12)]
        return float(np.median(diffs)) if diffs.size else 0.0


@dataclass(frozen=True)
class DerivedSource2D:
    """派生页的空间来源与当前扫描区间（可序列化，随结果页参数保存）。

    空间积分范围、裁剪和数据域在创建时冻结；``time_interval`` 由派生页独立
    持有并可继续编辑，旧帧号和上下限字段只是该区间的派生元数据。字段名沿用
    时间接口以兼容旧插件，实际物理量由可选 ``scan_axis`` 描述。
    """

    plugin_id: str
    action_id: str
    source_page_id: str
    source_page_kind: str
    axis_index: int
    integral_low: int
    integral_up: int
    integral_mid: int
    source_mode: str = "frame"
    frame_index: int = 0
    time_low: int = 0
    time_up: int = 0
    time_interval: Optional[Mapping[str, Any]] = None
    scope_id: str = "full"
    crop_rect: Optional[Tuple[int, int, int, int]] = None
    source_title: str = ""
    data_generation: int = 0

    def to_mapping(self) -> Dict[str, Any]:
        payload = {
            "plugin_id": self.plugin_id,
            "action_id": self.action_id,
            "source_page_id": self.source_page_id,
            "source_page_kind": self.source_page_kind,
            "axis_index": int(self.axis_index),
            "integral_low": int(self.integral_low),
            "integral_up": int(self.integral_up),
            "integral_mid": int(self.integral_mid),
            "source_mode": str(self.source_mode),
            "frame_index": int(self.frame_index),
            "time_low": int(self.time_low),
            "time_up": int(self.time_up),
            "time_interval": (
                None if self.time_interval is None else dict(self.time_interval)
            ),
            "scope_id": str(self.scope_id),
            "crop_rect": None if self.crop_rect is None else [int(v) for v in self.crop_rect],
            "source_title": str(self.source_title),
            "data_generation": int(self.data_generation),
        }
        return payload

    @classmethod
    def from_mapping(cls, value: Mapping[str, Any]) -> "DerivedSource2D":
        crop = value.get("crop_rect")
        return cls(
            plugin_id=str(value.get("plugin_id") or ""),
            action_id=str(value.get("action_id") or ""),
            source_page_id=str(value.get("source_page_id") or ""),
            source_page_kind=str(value.get("source_page_kind") or ""),
            axis_index=int(value.get("axis_index") or 0),
            integral_low=int(value.get("integral_low") or 0),
            integral_up=int(value.get("integral_up") or 0),
            integral_mid=int(value.get("integral_mid") or 0),
            source_mode=str(value.get("source_mode") or "frame"),
            frame_index=int(value.get("frame_index") or 0),
            time_low=int(value.get("time_low") or 0),
            time_up=int(value.get("time_up") or 0),
            time_interval=(
                dict(value["time_interval"])
                if isinstance(value.get("time_interval"), Mapping)
                else None
            ),
            scope_id=str(value.get("scope_id") or "full"),
            crop_rect=None if crop is None else tuple(int(v) for v in crop),
            source_title=str(value.get("source_title") or ""),
            data_generation=int(value.get("data_generation") or 0),
        )

    def describe(self) -> str:
        parts = [
            self.source_title or self.source_page_id,
            f"积分轴 {'XY'[int(self.axis_index)] if int(self.axis_index) in (0, 1) else self.axis_index}",
            f"{int(self.integral_low)}~{int(self.integral_up)}",
        ]
        if self.source_mode == "time_integral":
            parts.append(f"时间积分 {int(self.time_low)}~{int(self.time_up)}")
        else:
            parts.append(f"帧 {int(self.frame_index)}")
        if self.crop_rect is not None:
            parts.append("矩形裁剪")
        return " · ".join(str(part) for part in parts if part)


@dataclass(frozen=True)
class DerivedInput2D:
    """传给 :meth:`Plugin.compute_derived_result` 的只读输入。

    ``data`` 的顺序是 ``[采样轴, 曲线轴]``（当前为 ``[k, E]``），与 ``k_axis`` /
    ``e_axis`` 一一对应，**原始坐标排列**：宿主不在输入里做 E 翻转。完整轴
    （``k_axis_full`` / ``e_axis_full`` / ``integrated_axis``）保留未裁剪的坐标，
    供自动步长与标题使用。所有数组都是任务独占的只读缓冲区。
    """

    plugin_id: str
    source: DerivedSource2D
    params: Mapping[str, Any]
    data: np.ndarray
    k_axis: DerivedAxis
    e_axis: DerivedAxis
    k_axis_full: DerivedAxis
    e_axis_full: DerivedAxis
    integrated_axis: DerivedAxis
    source_title: str = ""
    frame_label: str = ""
    roi_label: str = ""
    data_generation: int = 0
    scan_axis: Optional[ScanAxisSpec] = None

    @property
    def shape(self) -> Tuple[int, int]:
        return (int(self.data.shape[0]), int(self.data.shape[1]))

    def describe(self) -> str:
        parts = [self.source_title or self.source.source_page_id, f"{self.shape[0]}×{self.shape[1]}"]
        if self.frame_label:
            parts.append(self.frame_label)
        if self.roi_label:
            parts.append(self.roi_label)
        return " · ".join(part for part in parts if part)


@dataclass(frozen=True)
class DerivedWaterfallResult:
    """插件交回的瀑布类派生结果：宿主负责建页、展示与导出。

    - ``k`` / ``sample_indices``：抽样后的物理动量坐标与它们在**完整未裁剪**动量
      轴上的下标（物理 k 升序）；采样身份由 ``sample_indices`` 唯一确定。
    - ``energy``：原始坐标排列的能量轴；``curves`` / ``raw_curves`` 的第二维与
      它一一对应。
    - ``curve_offsets`` 为 None 时宿主按 ``offset_step`` 生成均匀偏移。
    - ``title`` 是自动标题（含裁剪后缀），宿主只读展示，不识别具体插件；
      ``plot_title`` 是绘图/出版用的 ASCII 安全标题，为空时回退 ``title``
      （宿主画布不含中文字形，中文标题会出方框）。
    - ``params`` 记录解析后的参数（例如自动步长实际取到的值），供回显与复现。
    """

    k: Sequence[float]
    sample_indices: Sequence[int]
    energy: Sequence[float]
    raw_curves: np.ndarray
    curves: np.ndarray
    curve_offsets: Optional[Sequence[float]] = None
    offset_step: float = DEFAULT_WATERFALL_OFFSET_STEP
    title: str = ""
    plot_title: str = ""
    xlabel: str = "Intensity (normalized, arb. u.)"
    ylabel: str = "Energy"
    k_label: str = "k"
    integrated_label: str = ""
    integrated_range: Optional[Tuple[float, float]] = None
    integrated_center: Optional[float] = None
    params: Mapping[str, Any] = field(default_factory=dict)


def validate_derived_waterfall(
    result: DerivedWaterfallResult,
    source: Optional[DerivedInput2D] = None,
) -> DerivedWaterfallResult:
    """校验插件派生结果并转成宿主拥有的只读数值缓冲区。

    - 必须是 :class:`DerivedWaterfallResult`；
    - ``k`` / ``sample_indices`` / ``energy`` 必须一维、非空、等长；
    - ``curves`` / ``raw_curves`` 必须是 ``[len(k), len(energy)]`` 的二维数组；
    - ``k`` 与 ``energy`` 必须有限且严格排序（物理 k 升序、能量原始方向单调）；
    - 曲线允许 NaN 表示缺测，但拒绝正负无穷；
    - ``sample_indices`` 必须整数、非负，并落在完整动量轴范围内（有输入时）。
    """
    if not isinstance(result, DerivedWaterfallResult):
        raise DerivedResultError(
            f"派生结果必须是 DerivedWaterfallResult，收到 {type(result).__name__}。"
        )
    try:
        k = np.asarray(result.k, dtype=np.float64).reshape(-1)
        sample_indices = np.asarray(result.sample_indices)
        energy = np.asarray(result.energy, dtype=np.float64).reshape(-1)
        raw_curves = np.asarray(result.raw_curves, dtype=np.float64)
        curves = np.asarray(result.curves, dtype=np.float64)
    except (TypeError, ValueError) as exc:
        raise DerivedResultError(f"派生结果不是数值数组：{exc}") from exc
    if k.size == 0 or energy.size == 0:
        raise DerivedResultError("派生结果为空：至少需要一条曲线和一根能量轴。")
    if k.size != sample_indices.size:
        raise DerivedResultError("采样身份（sample_indices）与 k 坐标长度不一致。")
    if raw_curves.shape != curves.shape:
        raise DerivedResultError("归一化曲线与原始曲线形状不一致。")
    if curves.ndim != 2 or curves.shape != (k.size, energy.size):
        raise DerivedResultError(
            f"曲线形状 {curves.shape} 与坐标（{k.size} 条 × {energy.size} 点）不一致。"
        )
    if not np.all(np.isfinite(k)):
        raise DerivedResultError("动量坐标含缺测或非有限值，坐标必须完整。")
    if not np.all(np.isfinite(energy)):
        raise DerivedResultError("能量坐标含缺测或非有限值，坐标必须完整。")
    if k.size > 1 and np.any(np.diff(k) < 0):
        raise DerivedResultError("动量坐标必须按物理 k 升序排列。")
    if energy.size > 1 and np.any(np.diff(energy) == 0):
        raise DerivedResultError("能量坐标出现重复采样点。")
    if np.any(np.isinf(raw_curves)) or np.any(np.isinf(curves)):
        raise DerivedResultError("曲线含无穷值；缺测请用 NaN 表示。")
    if np.issubdtype(sample_indices.dtype, np.floating):
        if not np.all(sample_indices == np.floor(sample_indices)):
            raise DerivedResultError("采样身份（sample_indices）必须是整数下标。")
    sample_indices = sample_indices.astype(np.int64, copy=False)
    if np.any(sample_indices < 0):
        raise DerivedResultError("采样身份（sample_indices）不能为负数。")
    if source is not None:
        limit = int(np.asarray(source.k_axis_full.values).size)
        if limit and np.any(sample_indices >= limit):
            raise DerivedResultError(
                f"采样身份超出完整动量轴范围（0~{limit - 1}）。"
            )

    offsets = result.curve_offsets
    if offsets is not None:
        offsets = np.asarray(offsets, dtype=np.float64).reshape(-1)
        if offsets.size != k.size:
            raise DerivedResultError("曲线偏移与曲线数量不一致。")
        if not np.all(np.isfinite(offsets)):
            raise DerivedResultError("曲线偏移含非有限值。")
    offset_step = float(result.offset_step)
    if not np.isfinite(offset_step) or offset_step <= 0:
        raise DerivedResultError("偏移步长必须是有限正数。")

    def _frozen(values: np.ndarray) -> np.ndarray:
        array = np.array(values, dtype=np.float64, copy=True)
        array.setflags(write=False)
        return array

    integrated_range = result.integrated_range
    if integrated_range is not None:
        integrated_range = tuple(float(v) for v in integrated_range)
    integrated_center = (
        None if result.integrated_center is None else float(result.integrated_center)
    )
    return DerivedWaterfallResult(
        k=_frozen(k),
        sample_indices=np.array(sample_indices, dtype=np.int64, copy=True),
        energy=_frozen(energy),
        raw_curves=_frozen(raw_curves),
        curves=_frozen(curves),
        curve_offsets=None if offsets is None else _frozen(offsets),
        offset_step=offset_step,
        title=str(result.title or ""),
        plot_title=str(result.plot_title or ""),
        xlabel=str(result.xlabel or "Intensity (normalized, arb. u.)"),
        ylabel=str(result.ylabel or "Energy"),
        k_label=str(result.k_label or "k"),
        integrated_label=str(result.integrated_label or ""),
        integrated_range=integrated_range,
        integrated_center=integrated_center,
        params=dict(result.params or {}),
    )


@dataclass(frozen=True)
class DerivedPage:
    """当前派生结果页的只读描述（插件查询用）。"""

    plugin_id: str
    action_id: str
    page_id: str
    title: str
    params: Mapping[str, Any]
    source: DerivedSource2D


class PluginHostV3(PluginHostV2):
    """API 3 宿主：在 v2 的分析能力之外增加派生结果与设置。

    v1 / v2 插件拿到的仍是各自版本的接口；实现由主程序提供，图形操作一律由
    宿主在主线程完成。
    """

    api_version = 3

    # -- 默认值（宿主按插件 ID 保存，与逐页参数分离） ----------------------
    @abc.abstractmethod
    def defaults(self) -> Mapping[str, Any]:
        """该插件保存为「新建默认值」的参数；没有保存过时返回空字典。"""

    @abc.abstractmethod
    def set_defaults(self, values: Mapping[str, Any]) -> None:
        """保存默认值；只影响之后新建的派生页，已有页保持各自参数。"""

    # -- 当前派生结果页 ----------------------------------------------------
    @abc.abstractmethod
    def current_derived_page(self) -> Optional[DerivedPage]:
        """当前页是本插件创建的派生结果页时返回描述，否则返回 None。"""

    @abc.abstractmethod
    def update_current_derived_page(self, params: Mapping[str, Any]) -> bool:
        """把参数应用到当前派生页：先验证计算结果，通过后再提交。

        失败时保留上次成功结果与原有参数，原因由宿主展示；返回是否提交成功。
        """


# ---------------------------------------------------------------------------
# 体数据入场叠加层（API 5）
# ---------------------------------------------------------------------------

#: 宿主愿意渲染的点数区间；插件声明的点数按这个区间裁剪。
#: 上限按「入场期间每帧 ≤ 80 ms」定在 20 万：超过 6 万的粒子走点精灵。
MIN_INTRO_POINTS = 256
MAX_INTRO_POINTS = 200000
DEFAULT_INTRO_POINTS = 24000

#: 入场动画时长（秒）的允许区间；插件声明的时长按这个区间裁剪。
MIN_INTRO_DURATION = 0.2
MAX_INTRO_DURATION = 10.0

#: 叠加层的绘制形状：立方体（体素感）与点精灵（点数很大时的降级）。
INTRO_SHAPE_CUBE = "cube"
INTRO_SHAPE_POINT = "point"
INTRO_SHAPES = (INTRO_SHAPE_CUBE, INTRO_SHAPE_POINT)

#: ``size`` 的允许区间：相对体素边长的倍数。
MIN_INTRO_SIZE = 0.05
MAX_INTRO_SIZE = 8.0


class VolumeIntroError(PluginError):
    """插件交回的入场点集不符合契约。"""


@dataclass(frozen=True)
class VolumeIntroSource:
    """一次「体数据就绪」的只读描述：几何 + 宿主抽样出的目标体素。

    插件据此决定粒子从哪里出发、怎样运动；它拿不到整块强度数组，也不需要自己
    换算场景坐标——``targets`` 已经是宿主场景里的世界坐标。

    ``targets`` 与 ``weights`` 是宿主为本次入场独占准备的只读缓冲区：插件改不动
    它们，也不必复制一份。``weights`` 是**显示位置**（0 = 色带暗端，1 = 亮端），
    插件把它原样交回 :class:`VolumeIntroPoints` 的 ``scalars`` 时，粒子落在目标
    体素上的颜色与体渲染一致。

    ``kind`` 区分用途：``"intro"``（默认，入场）、``"exit"``（退场）与 ``"enter"``
    （吸回）。过渡时 ``shape`` / ``origin`` 描述**目标体素所在的那套网格**，插件据此
    决定散开范围；``"exit"`` 的粒子最终飞出视野外，不落在任何体素上。

    双视图定向迁移另用 :data:`MIGRATION_KINDS` 的 ``kind``：``"migrate_out"`` 从来源
    视图流出，``"migrate_in"`` 从目标视图边界涌入。此时 ``flow_direction`` /
    ``flow_distance`` / ``flow_phase`` 给出宿主算好的流向、逃逸距离与全局时间窗口；
    三个字段都有默认值，旧插件与旧构造调用不受影响。
    """

    plugin_id: str
    source_token: str
    page_id: str = ""
    page_title: str = ""
    full_shape: Tuple[int, int, int] = (0, 0, 0)
    data_bounds: Tuple[int, int, int, int, int, int] = (0, 0, 0, 0, 0, 0)
    shape: Tuple[int, int, int] = (0, 0, 0)
    spacing: Tuple[float, float, float] = (1.0, 1.0, 1.0)
    origin: Tuple[float, float, float] = (0.0, 0.0, 0.0)
    targets: np.ndarray = field(
        default_factory=lambda: np.zeros((0, 3), dtype=np.float32)
    )
    weights: np.ndarray = field(
        default_factory=lambda: np.zeros(0, dtype=np.float32)
    )
    max_points: int = MAX_INTRO_POINTS
    #: 用途：``"intro"``（入场，默认）、``"exit"``（退场）或 ``"enter"``（吸回）；
    #: 双视图迁移另取 :data:`MIGRATION_KINDS` 之一。
    kind: str = "intro"
    #: 迁移的世界方向（单位向量）：``"migrate_out"`` 指向目标视图边界，
    #: ``"migrate_in"`` 指向从来源视图边界飞入的方向。None 表示没有方向信息，
    #: 插件回退到自己的默认方向。
    flow_direction: Optional[Tuple[float, float, float]] = None
    #: 沿 ``flow_direction`` 保证穿出 / 源自视口边界外的世界距离；0 表示宿主没有
    #: 估算，插件按数据体大小兜底。
    flow_distance: float = 0.0
    #: 本侧粒子在全局迁移时间轴里的起止窗口（0~1），插件据此对齐两端的节奏。
    flow_phase: Tuple[float, float] = (0.0, 1.0)

    @property
    def point_count(self) -> int:
        return int(np.asarray(self.targets).shape[0])

    @property
    def extent(self) -> np.ndarray:
        """数据体在场景里的边长（各轴两端体素中心之间的距离）。"""
        counts = np.asarray(self.shape, dtype=np.float64)
        return np.maximum(counts - 1.0, 0.0) * np.asarray(self.spacing, dtype=np.float64)

    @property
    def center(self) -> np.ndarray:
        """数据体在场景里的中心。"""
        return np.asarray(self.origin, dtype=np.float64) + 0.5 * self.extent

    @property
    def half_diagonal(self) -> float:
        """数据体包围盒的半对角线长度；粒子出发的散开范围以它为基准。"""
        return float(0.5 * np.linalg.norm(self.extent))


@dataclass(frozen=True)
class VolumeIntroPoints:
    """插件交回的一帧叠加点集（纯数据，宿主负责渲染）。

    ``positions`` 是场景世界坐标，形状 ``(N, 3)``；``landing`` 是与点数等长的
    **落位进度**（0~1）：该粒子在时间线的哪个进度精确到达自己的目标体素。宿主
    按它决定粒子落位后何时淡出，以及目标体素周围的真实体素何时点亮；``scalars``
    是与点数等长的显示位置（0~1），宿主按当前色带取色；``opacity`` 是整层不透明度；
    ``size`` 是相对体素边长的倍数；``shape`` 取 :data:`INTRO_SHAPES` 之一。

    ``landing`` 从 API 5 起是必填字段：没有它宿主无法把「粒子落位」与「体素点亮」
    对齐，只能退回整层切换，所以缺字段的点集一律按 :class:`VolumeIntroError` 拒绝。
    同一粒子在一次入场里的落位进度必须保持不变；第 0 帧的点数必须等于
    :attr:`VolumeIntroSource.point_count`，且顺序与 ``targets`` 一一对应——宿主用
    第 0 帧的 ``landing`` 给每个目标体素定到达时间。

    ``alpha`` 是可选的逐点不透明度（与点数等长，0~1）：给出时宿主把它乘进这一帧
    的颜色；不给时按整层 ``opacity`` 处理。入场路径不使用它。
    """

    positions: np.ndarray
    landing: np.ndarray
    scalars: Optional[np.ndarray] = None
    opacity: float = 1.0
    size: float = 1.0
    shape: str = INTRO_SHAPE_CUBE
    alpha: Optional[np.ndarray] = None


def _finite_intro_float(value) -> Optional[float]:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if np.isfinite(number) else None


def validate_volume_intro_points(
    points, *, max_points: int = MAX_INTRO_POINTS
) -> VolumeIntroPoints:
    """校验并冻结插件交回的一帧；不合格时抛 :class:`VolumeIntroError`。

    与分析曲线、派生结果同一套做法：宿主先验证再渲染，插件的异常输入只会让本次
    入场结束，不会把非法数据送进 VTK。
    """
    if not isinstance(points, VolumeIntroPoints):
        raise VolumeIntroError(
            f"入场点集必须是 VolumeIntroPoints，收到 {type(points).__name__}。"
        )
    try:
        positions = np.asarray(points.positions, dtype=np.float64)
    except (TypeError, ValueError) as exc:
        raise VolumeIntroError(f"入场点集不是数值数组：{exc}") from exc
    if positions.ndim != 2 or positions.shape[1] != 3:
        raise VolumeIntroError(f"入场点集形状 {positions.shape} 必须是 (N, 3)。")
    count = int(positions.shape[0])
    limit = int(max_points)
    if count == 0:
        raise VolumeIntroError("入场点集为空：至少需要一个点。")
    if count > limit:
        raise VolumeIntroError(f"入场点集有 {count} 个点，超过宿主上限 {limit}。")
    if not np.all(np.isfinite(positions)):
        raise VolumeIntroError("入场点集含非有限坐标。")

    scalars = None
    if points.scalars is not None:
        try:
            scalars = np.asarray(points.scalars, dtype=np.float64).reshape(-1)
        except (TypeError, ValueError) as exc:
            raise VolumeIntroError(f"入场标量不是数值数组：{exc}") from exc
        if scalars.size != count:
            raise VolumeIntroError(
                f"入场标量长度 {scalars.size} 与点数 {count} 不一致。"
            )
        if not np.all(np.isfinite(scalars)):
            raise VolumeIntroError("入场标量含非有限值。")
        scalars = np.clip(scalars, 0.0, 1.0)

    landing_raw = getattr(points, "landing", None)
    if landing_raw is None:
        raise VolumeIntroError("入场点集缺少落位进度 landing（API 5 起必填）。")
    try:
        landing = np.asarray(landing_raw, dtype=np.float64).reshape(-1)
    except (TypeError, ValueError) as exc:
        raise VolumeIntroError(f"入场落位进度不是数值数组：{exc}") from exc
    if landing.size != count:
        raise VolumeIntroError(
            f"入场落位进度长度 {landing.size} 与点数 {count} 不一致。"
        )
    if not np.all(np.isfinite(landing)):
        raise VolumeIntroError("入场落位进度含非有限值。")
    landing = np.clip(landing, 0.0, 1.0)

    alpha = None
    if getattr(points, "alpha", None) is not None:
        try:
            alpha = np.asarray(points.alpha, dtype=np.float64).reshape(-1)
        except (TypeError, ValueError) as exc:
            raise VolumeIntroError(f"入场逐点不透明度不是数值数组：{exc}") from exc
        if alpha.size != count:
            raise VolumeIntroError(
                f"入场逐点不透明度长度 {alpha.size} 与点数 {count} 不一致。"
            )
        if not np.all(np.isfinite(alpha)):
            raise VolumeIntroError("入场逐点不透明度含非有限值。")
        alpha = np.clip(alpha, 0.0, 1.0)

    opacity = _finite_intro_float(points.opacity)
    if opacity is None:
        raise VolumeIntroError("入场不透明度必须是有限数值。")
    size = _finite_intro_float(points.size)
    if size is None:
        raise VolumeIntroError("入场尺寸必须是有限数值。")
    shape = str(points.shape or INTRO_SHAPE_CUBE)
    if shape not in INTRO_SHAPES:
        raise VolumeIntroError(
            f"入场形状 {shape!r} 不受支持，可用：{'、'.join(INTRO_SHAPES)}。"
        )
    return VolumeIntroPoints(
        positions=read_only_array(positions, dtype=np.float32),
        landing=read_only_array(landing, dtype=np.float32),
        scalars=None if scalars is None else read_only_array(scalars, dtype=np.float32),
        alpha=None if alpha is None else read_only_array(alpha, dtype=np.float32),
        opacity=float(min(1.0, max(0.0, opacity))),
        size=float(min(MAX_INTRO_SIZE, max(MIN_INTRO_SIZE, size))),
        shape=shape,
    )


class PluginHostV4(PluginHostV3):
    """API 4 宿主：在 v3 之上增加体数据入场叠加层的重播入口。

    入场由宿主在体数据就绪时主动发起（加载新数据后的第一次三维渲染），插件不能
    自行开始；插件面板里的「重播」按钮通过这里请求宿主再播一次。
    """

    api_version = 4

    @abc.abstractmethod
    def replay_volume_intro(self) -> bool:
        """对当前三维视图里的体数据重新播放一次入场叠加层。

        当前不是三维视图、没有可渲染的体数据，或本插件没有声明入场能力时返回
        False；返回 True 只表示宿主已开始播放，结果由宿主通知插件。
        """


class PluginHostV5(PluginHostV4):
    """API 5 宿主：入场叠加层要求每粒子落位进度。

    与 v4 的差别只在入场点集的契约：:class:`VolumeIntroPoints` 必须带 ``landing``，
    宿主据此在粒子落位时逐体素点亮真实体素；宿主接口本身没有新增方法。
    """

    api_version = 5


# ---------------------------------------------------------------------------
# 可调用动作与数值任务（API 6）
# ---------------------------------------------------------------------------

API_VERSION_V6 = 6

#: 完整动作 id 的格式：plugin:<plugin_id>:<action_id>。
_ACTION_PLUGIN_ID_RE = re.compile(r"[a-z][a-z0-9_-]{1,47}")
_ACTION_LOCAL_ID_RE = re.compile(r"[a-z][a-z0-9_]{0,47}")
_ACTION_ID_RE = re.compile(
    r"plugin:(?P<plugin_id>[a-z][a-z0-9_-]{1,47}):(?P<action_id>[a-z][a-z0-9_]{0,47})"
)
_PARAMETER_NAME_RE = re.compile(r"[a-z][a-z0-9_]{0,47}")

ACTION_KIND_CURVE = "curve"
ACTION_KIND_CURVES = "curves"
ACTION_KIND_MAP2D = "map2d"
ACTION_KIND_VOLUME3D = "volume3d"
ACTION_KIND_VOLUME4D = "volume4d"
ACTION_KINDS = (
    ACTION_KIND_CURVE,
    ACTION_KIND_CURVES,
    ACTION_KIND_MAP2D,
    ACTION_KIND_VOLUME3D,
    ACTION_KIND_VOLUME4D,
)
PAGE_ACTION_KINDS = (ACTION_KIND_CURVE, ACTION_KIND_CURVES, ACTION_KIND_MAP2D)
VOLUME_ACTION_KINDS = (ACTION_KIND_VOLUME3D, ACTION_KIND_VOLUME4D)

SIDE_EFFECT_READ_ONLY = "read_only"
SIDE_EFFECT_CREATES_PAGE = "creates_page"
SIDE_EFFECT_WRITES_FILE = "writes_file"
ACTION_SIDE_EFFECTS = (
    SIDE_EFFECT_READ_ONLY,
    SIDE_EFFECT_CREATES_PAGE,
    SIDE_EFFECT_WRITES_FILE,
)

PARAMETER_TYPE_NUMBER = "number"
PARAMETER_TYPE_INTEGER = "integer"
PARAMETER_TYPE_BOOLEAN = "boolean"
PARAMETER_TYPE_STRING = "string"
PARAMETER_TYPE_CHOICE = "choice"
ACTION_PARAMETER_TYPES = (
    PARAMETER_TYPE_NUMBER,
    PARAMETER_TYPE_INTEGER,
    PARAMETER_TYPE_BOOLEAN,
    PARAMETER_TYPE_STRING,
    PARAMETER_TYPE_CHOICE,
)

VOLUME_ROLES_3D = ("X", "Y", "E")
VOLUME_ROLES_4D = ("X", "Y", "E", "T")

#: API 7 轴向切片支持的方向顺序：xy -> 切掉 E 轴（axis_index=2），xz -> 切掉 Y 轴（1），
#: yz -> 切掉 X 轴（0）。
AXIS_SLICE_PLANES = ("xy", "xz", "yz")

DEFAULT_NUMERIC_TASK_TIMEOUT = 60.0
MAX_NUMERIC_TASKS = 8
MAX_NUMERIC_INPUT_BYTES = 512 * 1024 * 1024
MAX_NUMERIC_OUTPUT_BYTES = 512 * 1024 * 1024
MAX_NUMERIC_POINTS = 200_000
MAX_NUMERIC_CURVES = 12
MAX_NUMERIC_MAP_CELLS = 4_000_000
PREVIEW_VALUES = 8

ERROR_INVALID_ACTION_ID = "invalid_action_id"
ERROR_UNKNOWN_PLUGIN = "unknown_plugin"
ERROR_UNKNOWN_ACTION = "unknown_action"
ERROR_PLUGIN_NOT_LOADED = "plugin_not_loaded"
ERROR_UNDECLARED_CAPABILITY = "undeclared_capability"
ERROR_INVALID_DECLARATION = "invalid_declaration"
ERROR_WRONG_INPUT_KIND = "wrong_input_kind"
ERROR_INVALID_PARAMS = "invalid_params"
ERROR_INVALID_BINDING = "invalid_binding"
ERROR_STALE_INSTANCE = "stale_instance"
ERROR_INPUT_UNAVAILABLE = "input_unavailable"
ERROR_NOT_3D_PAGE = "not_3d_page"
ERROR_NOT_CURRENT_PAGE = "not_current_page"
ERROR_INACTIVE_SOURCE = "inactive_source"
ERROR_CROP_EMPTY = "crop_empty"
ERROR_SLICE_FAILED = "slice_failed"
ERROR_MAX_VIEWS = "max_views"
ERROR_TASK_BUSY = "task_busy"
ERROR_CANCELLED = "cancelled"
ERROR_TIMEOUT = "timeout"
ERROR_RESOURCE_LIMIT = "resource_limit"
ERROR_PLUGIN_ERROR = "plugin_error"
ERROR_OUTPUT_WRONG_KIND = "output_wrong_kind"
ERROR_OUTPUT_WRONG_SHAPE = "output_wrong_shape"
ERROR_OUTPUT_NON_MONOTONIC = "output_non_monotonic_coordinates"
ERROR_OUTPUT_NON_FINITE_COORDS = "output_non_finite_coordinates"
ERROR_OUTPUT_NON_FINITE_VALUES = "output_non_finite_values"
ERROR_OUTPUT_INVALID_AXES = "output_invalid_axes"
ERROR_OUTPUT_INVALID_UNIT = "output_invalid_unit"
ERROR_OUTPUT_INVALID_LABEL = "output_invalid_label"
ERROR_OUTPUT_EMPTY = "output_empty"
ERROR_OUTPUT_TOO_LARGE = "output_too_large"
ERROR_OUTPUT_INVALID_PARAMS = "output_invalid_params"
ERROR_RESULT_REGISTER_FAILED = "result_register_failed"


class PluginActionError(PluginError):
    """动作声明、参数、输入、分派或任务失败；带稳定的错误码。"""

    def __init__(self, code, message="", *, details=None, **extra):
        self.code = str(code or "invalid_request")
        self.message = str(message or self.code)
        merged = dict(details or {})
        merged.update(extra)
        self.details = merged
        super().__init__(self.message)


class ActionDeclarationError(PluginActionError):
    """动作声明数据不合法。"""


class NumericOutputError(PluginActionError):
    """数值输出不符合声明契约。"""


class NumericTaskError(PluginActionError):
    """数值任务失败、取消或超时。"""

    def __init__(self, code, message="", *, status="failed", details=None, **extra):
        self.status = str(status or "failed")
        super().__init__(code, message, details=details, **extra)


@dataclass(frozen=True)
class ActionParameter:
    """动作参数声明：名称、类型、单位、默认值与范围/选项。"""

    name: str
    type: str = PARAMETER_TYPE_NUMBER
    unit: str = ""
    default: Any = None
    minimum: Optional[float] = None
    maximum: Optional[float] = None
    choices: Tuple[Any, ...] = ()
    required: bool = False
    description: str = ""

    def to_mapping(self) -> Dict[str, Any]:
        return {
            "name": str(self.name),
            "type": str(self.type),
            "unit": str(self.unit or ""),
            "default": self.default,
            "minimum": None if self.minimum is None else float(self.minimum),
            "maximum": None if self.maximum is None else float(self.maximum),
            "choices": list(self.choices),
            "required": bool(self.required),
            "description": str(self.description or ""),
        }


@dataclass(frozen=True)
class PluginAction:
    """插件公开的一个可调用动作；声明先经宿主校验才会生效。"""

    action_id: str
    inputs: Tuple[str, ...] = (ACTION_KIND_CURVE,)
    params: Tuple[ActionParameter, ...] = ()
    output: str = ACTION_KIND_CURVE
    side_effect: str = SIDE_EFFECT_READ_ONLY
    title: str = ""
    description: str = ""


@dataclass(frozen=True)
class NumericAxis:
    """一条数值轴：角色、只读坐标、标签与单位。"""

    role: str
    values: np.ndarray
    label: str = ""
    unit: str = ""
    source: str = SOURCE_FILE

    @property
    def axis_label(self) -> str:
        return _axis_label(self.label or self.role, self.unit)

    def to_mapping(self) -> Dict[str, Any]:
        values = np.asarray(self.values).reshape(-1)
        return {
            "role": str(self.role),
            "label": str(self.label or ""),
            "unit": str(self.unit or ""),
            "source": str(self.source or SOURCE_INDEX),
            "size": int(values.size),
            "start": float(values[0]) if values.size else None,
            "end": float(values[-1]) if values.size else None,
        }


def _freeze_input_array(values) -> np.ndarray:
    array = np.array(values, copy=True)
    array.setflags(write=False)
    return array


def _raise_if_cancel_requested(cancel) -> None:
    if cancel is None:
        return
    method = getattr(cancel, "raise_if_cancelled", None)
    if callable(method):
        method()
        return
    if bool(getattr(cancel, "cancelled", False)):
        raise AnalysisCancelled("数值任务已取消。")


_UNCHANGED_INPUT = object()


@dataclass(frozen=True)
class NumericBlock:
    """体数据输入的一个只读分块；start/stop 是输入窗口内该轴的闭区间下标。"""

    index: int
    axis: str
    start: int
    stop: int
    data: np.ndarray
    axis_values: np.ndarray

    @property
    def shape(self) -> Tuple[int, ...]:
        return tuple(int(value) for value in np.asarray(self.data).shape)

    @property
    def size(self) -> int:
        return int(self.stop - self.start + 1)


class NumericInput:
    """交给数值动作计算入口的只读输入。

    体数据输入默认由宿主惰性持有：捕获时不复制整个窗口，插件通过
    blocks(axis, size, overlap=0, cancel=None) 逐块读取；访问 data 属性时才
    按需物化整个窗口。
    """

    def __init__(
        self,
        kind: str,
        data: Any = None,
        axes: Tuple[NumericAxis, ...] = (),
        series_labels: Tuple[str, ...] = (),
        value_label: str = "",
        value_unit: str = "",
        plugin_id: str = "",
        source_id: str = "",
        source_title: str = "",
        page_id: str = "",
        page_title: str = "",
        snapshot_id: str = "",
        data_generation: int = 0,
        scope_id: str = "full",
        frames: Tuple[int, ...] = (),
        reference_frames: Tuple[int, ...] = (),
        ranges: Optional[Mapping[str, Tuple[int, int]]] = None,
        scan_axis: Optional[ScanAxisSpec] = None,
        source: Optional[Mapping[str, Any]] = None,
        *,
        volume_reader=None,
    ):
        self.kind = str(kind or "")
        self._data = data
        self._volume_reader = volume_reader
        self.axes = tuple(axes or ())
        self.series_labels = tuple(series_labels or ())
        self.value_label = str(value_label or "")
        self.value_unit = str(value_unit or "")
        self.plugin_id = str(plugin_id or "")
        self.source_id = str(source_id or "")
        self.source_title = str(source_title or "")
        self.page_id = str(page_id or "")
        self.page_title = str(page_title or "")
        self.snapshot_id = str(snapshot_id or "")
        self.data_generation = int(data_generation or 0)
        self.scope_id = str(scope_id or "full")
        self.frames = tuple(int(frame) for frame in (frames or ()))
        self.reference_frames = tuple(int(frame) for frame in (reference_frames or ()))
        self.ranges = dict(ranges or {})
        self.scan_axis = scan_axis
        self.source = dict(source or {})

    @property
    def lazy(self) -> bool:
        """是否由宿主惰性持有（捕获时不复制整个窗口）。"""
        return self._volume_reader is not None

    @property
    def materialized(self) -> bool:
        """整窗数组是否已经被物化。"""
        return self._data is not None

    @property
    def data(self) -> np.ndarray:
        if self._data is None:
            if self._volume_reader is None:
                raise PluginActionError(ERROR_INPUT_UNAVAILABLE, "数值输入缺少数据。")
            materialized = _freeze_input_array(self._volume_reader.read(None, 0, 0))
            self._data = materialized
        return self._data

    @property
    def shape(self) -> Tuple[int, ...]:
        if self._data is not None:
            return tuple(int(value) for value in np.asarray(self._data).shape)
        if self._volume_reader is not None:
            return tuple(int(value) for value in getattr(self._volume_reader, "shape", ()))
        return ()

    @property
    def dtype(self):
        if self._data is not None:
            return np.asarray(self._data).dtype
        if self._volume_reader is not None:
            return np.dtype(getattr(self._volume_reader, "dtype", np.float64))
        return np.dtype(np.float64)

    @property
    def nbytes(self) -> int:
        shape = self.shape
        if not shape:
            return 0
        itemsize = int(np.dtype(self.dtype).itemsize)
        total = 1
        for size in shape:
            total *= int(size)
        return int(total * itemsize)

    @property
    def reference_positions(self) -> Tuple[int, ...]:
        positions = []
        for frame in self.reference_frames:
            for index, current in enumerate(self.frames):
                if int(current) == int(frame):
                    positions.append(index)
                    break
        return tuple(positions)

    def axis(self, role_or_index):
        if isinstance(role_or_index, (int, np.integer)) and not isinstance(role_or_index, bool):
            return self.axes[int(role_or_index)]
        key = str(role_or_index)
        for axis in self.axes:
            if str(axis.role) == key:
                return axis
        raise KeyError(key)

    def describe(self) -> str:
        parts = [self.page_title or self.source_title or self.page_id or self.source_id or self.kind]
        if self.shape:
            parts.append("×".join(str(value) for value in self.shape))
        if self.frames:
            parts.append("帧 " + ",".join(str(frame) for frame in self.frames))
        return " · ".join(part for part in parts if part)

    def _block_axis(self, axis):
        if isinstance(axis, (int, np.integer)) and not isinstance(axis, bool):
            index = int(axis)
            if index < 0 or index >= len(self.axes):
                raise PluginActionError(
                    ERROR_INVALID_BINDING,
                    f"块轴下标 {index} 超出范围 0~{len(self.axes) - 1}。",
                    axis=index,
                )
            return index, str(self.axes[index].role)
        key = str(axis or "")
        for index, item in enumerate(self.axes):
            if str(item.role) == key:
                return index, str(item.role)
        upper = key.upper()
        for index, item in enumerate(self.axes):
            if str(item.role).upper() == upper:
                return index, str(item.role)
        roles = [str(item.role) for item in self.axes]
        raise PluginActionError(
            ERROR_INVALID_BINDING,
            f"未知的块轴 {axis!r}；可用：{'、'.join(roles) or '（无）'}。",
            axis=key,
            roles=roles,
        )

    def _read_block_direct(self, role: str, start: int, stop: int) -> np.ndarray:
        if self._volume_reader is not None:
            return _freeze_input_array(self._volume_reader.read(role, int(start), int(stop)))
        data = self.data
        slices = []
        for item in self.axes:
            if str(item.role) == role:
                slices.append(slice(int(start), int(stop) + 1))
            else:
                slices.append(slice(None))
        return _freeze_input_array(data[tuple(slices)])

    def blocks(self, axis, size: int, *, overlap: int = 0, cancel=None):
        """按轴分块读取只读体数据窗口；start/stop 为闭区间局部下标。

        每次只读取并返回一个块，内存占用受块大小约束。四维体数据的扫描轴 T
        永远不会被切开：请求沿 T 分块时 size 被忽略，只返回一个包含全部已选
        扫描帧的块（start=0, stop=len(frames)-1）。cancel 可为 CancelToken，
        每块读取前检查取消。
        """
        if self.kind not in VOLUME_ACTION_KINDS:
            raise PluginActionError(
                ERROR_WRONG_INPUT_KIND,
                "只有三维或四维体数据输入支持分块读取。",
                input_kind=self.kind,
            )
        if isinstance(size, bool) or not isinstance(size, (int, np.integer)) or int(size) <= 0:
            raise PluginActionError(ERROR_INVALID_BINDING, "分块大小 size 必须是正整数。", size=size)
        size_value = int(size)
        if isinstance(overlap, bool) or not isinstance(overlap, (int, np.integer)) or int(overlap) < 0:
            raise PluginActionError(ERROR_INVALID_BINDING, "overlap 必须是非负整数。", overlap=overlap)
        overlap_value = int(overlap)
        if overlap_value >= size_value:
            raise PluginActionError(
                ERROR_INVALID_BINDING,
                "overlap 必须小于分块大小。",
                size=size_value,
                overlap=overlap_value,
            )
        axis_index, role = self._block_axis(axis)
        axis_length = int(np.asarray(self.axes[axis_index].values).size)
        if axis_length <= 0:
            windows = []
        elif role == "T" and self.kind == ACTION_KIND_VOLUME4D:
            windows = [(0, axis_length - 1)]
        else:
            windows = []
            step = size_value - overlap_value
            start = 0
            while start < axis_length:
                stop = min(axis_length - 1, start + size_value - 1)
                windows.append((start, stop))
                if stop >= axis_length - 1:
                    break
                start += step

        def iterate():
            for block_index, (start, stop) in enumerate(windows):
                _raise_if_cancel_requested(cancel)
                block_data = self._read_block_direct(role, start, stop)
                axis_values = _freeze_input_array(
                    np.asarray(self.axes[axis_index].values)[start : stop + 1]
                )
                yield NumericBlock(
                    index=block_index,
                    axis=role,
                    start=start,
                    stop=stop,
                    data=block_data,
                    axis_values=axis_values,
                )

        return iterate()

    def _frozen_with(self, *, data=_UNCHANGED_INPUT, axes=None) -> "NumericInput":
        new_data = self._data if data is _UNCHANGED_INPUT else data
        return NumericInput(
            kind=self.kind,
            data=new_data,
            axes=tuple(self.axes if axes is None else axes),
            series_labels=self.series_labels,
            value_label=self.value_label,
            value_unit=self.value_unit,
            plugin_id=self.plugin_id,
            source_id=self.source_id,
            source_title=self.source_title,
            page_id=self.page_id,
            page_title=self.page_title,
            snapshot_id=self.snapshot_id,
            data_generation=self.data_generation,
            scope_id=self.scope_id,
            frames=self.frames,
            reference_frames=self.reference_frames,
            ranges=self.ranges,
            scan_axis=self.scan_axis,
            source=self.source,
            volume_reader=self._volume_reader,
        )


@dataclass(frozen=True)
class NumericCurveSeries:
    """曲线组里的一条曲线。"""

    label: str
    y: Sequence[float]


@dataclass(frozen=True)
class NumericCurvesResult:
    """曲线组数值结果。"""

    x: Sequence[float]
    series: Sequence[NumericCurveSeries]
    x_label: str = "x"
    x_unit: str = ""
    y_label: str = "Intensity"
    y_unit: str = ""
    title: str = ""
    params: Mapping[str, Any] = field(default_factory=dict)

    def x_axis_label(self) -> str:
        return _axis_label(self.x_label, self.x_unit)

    def y_axis_label(self) -> str:
        return _axis_label(self.y_label, self.y_unit)


@dataclass(frozen=True)
class NumericMap2D:
    """二维数值结果；data 形状为 [len(x), len(y)]。"""

    x: Sequence[float]
    y: Sequence[float]
    data: np.ndarray
    x_label: str = "x"
    y_label: str = "y"
    x_unit: str = ""
    y_unit: str = ""
    value_label: str = "Intensity"
    value_unit: str = ""
    title: str = ""
    params: Mapping[str, Any] = field(default_factory=dict)

    def x_axis_label(self) -> str:
        return _axis_label(self.x_label, self.x_unit)

    def y_axis_label(self) -> str:
        return _axis_label(self.y_label, self.y_unit)


@dataclass(frozen=True)
class NumericVolumeResult:
    """三维或四维数值结果；kind 可留空，由动作声明的输出类型决定。"""

    data: np.ndarray
    axes: Sequence[NumericAxis]
    kind: str = ""
    label: str = ""
    unit: str = ""
    name: str = ""
    title: str = ""
    params: Mapping[str, Any] = field(default_factory=dict)


def format_action_id(plugin_id, action_id) -> str:
    """校验并格式化完整动作 id：plugin:<plugin_id>:<action_id>。"""
    plugin_text = str(plugin_id or "")
    action_text = str(action_id or "")
    if not _ACTION_PLUGIN_ID_RE.fullmatch(plugin_text):
        raise ActionDeclarationError(
            ERROR_INVALID_ACTION_ID,
            f"插件 id {plugin_text!r} 不符合动作标识格式。",
            plugin_id=plugin_text,
        )
    if not _ACTION_LOCAL_ID_RE.fullmatch(action_text):
        raise ActionDeclarationError(
            ERROR_INVALID_ACTION_ID,
            f"动作 id {action_text!r} 只能由小写字母、数字和下划线组成，且以字母开头（1~48 字符）。",
            action_id=action_text,
        )
    return f"plugin:{plugin_text}:{action_text}"


def parse_action_id(value) -> Tuple[str, str]:
    """解析 plugin:<plugin_id>:<action_id>；不合法时抛出带错误码的异常。"""
    if not isinstance(value, str):
        raise PluginActionError(ERROR_INVALID_ACTION_ID, "动作标识必须是字符串。")
    match = _ACTION_ID_RE.fullmatch(value)
    if match is None:
        raise PluginActionError(
            ERROR_INVALID_ACTION_ID,
            f"动作标识 {value!r} 格式应为 plugin:<插件 id>:<动作 id>。",
            action_id=str(value),
        )
    return match.group("plugin_id"), match.group("action_id")


def _json_scalar(value, *, field: str, code: str):
    if value is None or isinstance(value, (str, bool)):
        return value
    if isinstance(value, (int, np.integer)) and not isinstance(value, bool):
        return int(value)
    if isinstance(value, (float, np.floating)) and not isinstance(value, bool):
        number = float(value)
        if not np.isfinite(number):
            raise ActionDeclarationError(code, f"{field} 必须是有限数值。", field=field)
        return number
    raise ActionDeclarationError(code, f"{field} 必须是 JSON 标量。", field=field)


def _same_choice(left, right) -> bool:
    if isinstance(left, bool) or isinstance(right, bool):
        return type(left) is type(right) and left == right
    if isinstance(left, (int, float)) and isinstance(right, (int, float)):
        return float(left) == float(right)
    return type(left) is type(right) and left == right


def _coerce_parameter(raw, index: int) -> ActionParameter:
    if isinstance(raw, ActionParameter):
        return raw
    if not isinstance(raw, Mapping):
        raise ActionDeclarationError(
            ERROR_INVALID_DECLARATION,
            f"第 {index + 1} 个参数声明必须是 ActionParameter 或映射。",
            index=index,
        )
    allowed = {
        "name", "type", "unit", "default", "minimum", "maximum", "min", "max",
        "choices", "required", "description",
    }
    unknown = sorted(str(key) for key in raw if key not in allowed)
    if unknown:
        raise ActionDeclarationError(
            ERROR_INVALID_DECLARATION,
            f"参数声明含未知字段：{', '.join(unknown)}。",
            fields=unknown,
        )
    minimum = raw.get("minimum", raw.get("min"))
    maximum = raw.get("maximum", raw.get("max"))
    choices = raw.get("choices", ())
    if isinstance(choices, (list, tuple)):
        choices = tuple(choices)
    else:
        raise ActionDeclarationError(
            ERROR_INVALID_DECLARATION,
            "参数 choices 必须是列表或元组。",
            parameter=str(raw.get("name") or ""),
        )
    return ActionParameter(
        name=str(raw.get("name") or ""),
        type=str(raw.get("type") or PARAMETER_TYPE_NUMBER),
        unit=str(raw.get("unit") or ""),
        default=raw.get("default"),
        minimum=minimum,
        maximum=maximum,
        choices=choices,
        required=bool(raw.get("required", False)),
        description=str(raw.get("description") or ""),
    )


def _validate_parameter_value(parameter: ActionParameter, value, *, error_code: str):
    kind = parameter.type
    name = parameter.name
    if kind == PARAMETER_TYPE_NUMBER:
        if isinstance(value, bool) or not isinstance(value, (int, float, np.integer, np.floating)):
            raise PluginActionError(error_code, f"参数 {name} 必须是数值。", param=name, reason="wrong_type")
        number = float(value)
        if not np.isfinite(number):
            raise PluginActionError(error_code, f"参数 {name} 必须是有限数值。", param=name, reason="not_finite")
    elif kind == PARAMETER_TYPE_INTEGER:
        if isinstance(value, bool):
            raise PluginActionError(error_code, f"参数 {name} 必须是整数。", param=name, reason="wrong_type")
        if isinstance(value, (int, np.integer)):
            number = int(value)
        elif isinstance(value, (float, np.floating)) and np.isfinite(value) and float(value).is_integer():
            number = int(value)
        else:
            raise PluginActionError(error_code, f"参数 {name} 必须是整数。", param=name, reason="wrong_type")
    elif kind == PARAMETER_TYPE_BOOLEAN:
        if not isinstance(value, (bool, np.bool_)):
            raise PluginActionError(error_code, f"参数 {name} 必须是布尔值。", param=name, reason="wrong_type")
        return bool(value)
    elif kind == PARAMETER_TYPE_STRING:
        if not isinstance(value, str):
            raise PluginActionError(error_code, f"参数 {name} 必须是字符串。", param=name, reason="wrong_type")
        return str(value)
    elif kind == PARAMETER_TYPE_CHOICE:
        for choice in parameter.choices:
            if _same_choice(value, choice):
                return choice
        raise PluginActionError(
            error_code,
            f"参数 {name} 的取值不在允许选项内。",
            param=name,
            reason="not_in_choices",
        )
    else:
        raise PluginActionError(error_code, f"参数 {name} 的类型 {kind!r} 不受支持。", param=name)

    if kind in (PARAMETER_TYPE_NUMBER, PARAMETER_TYPE_INTEGER):
        if parameter.minimum is not None and number < parameter.minimum:
            raise PluginActionError(
                error_code,
                f"参数 {name} 小于允许下限 {parameter.minimum}。",
                param=name,
                reason="out_of_range",
                minimum=float(parameter.minimum),
            )
        if parameter.maximum is not None and number > parameter.maximum:
            raise PluginActionError(
                error_code,
                f"参数 {name} 大于允许上限 {parameter.maximum}。",
                param=name,
                reason="out_of_range",
                maximum=float(parameter.maximum),
            )
    return number


def _validate_parameter(parameter: ActionParameter, index: int) -> ActionParameter:
    if not isinstance(parameter, ActionParameter):
        raise ActionDeclarationError(ERROR_INVALID_DECLARATION, f"第 {index + 1} 个参数不是 ActionParameter。")
    name = str(parameter.name or "")
    if not _PARAMETER_NAME_RE.fullmatch(name):
        raise ActionDeclarationError(
            ERROR_INVALID_DECLARATION,
            f"参数名 {name!r} 只能由小写字母、数字和下划线组成，且以字母开头。",
            param=name,
        )
    kind = str(parameter.type or "")
    if kind not in ACTION_PARAMETER_TYPES:
        raise ActionDeclarationError(
            ERROR_INVALID_DECLARATION,
            f"参数 {name} 的类型 {kind!r} 不受支持；可用：{'、'.join(ACTION_PARAMETER_TYPES)}。",
            param=name,
        )
    if not isinstance(parameter.unit, str):
        raise ActionDeclarationError(ERROR_INVALID_DECLARATION, f"参数 {name} 的 unit 必须是字符串。", param=name)
    if not isinstance(parameter.description, str):
        raise ActionDeclarationError(ERROR_INVALID_DECLARATION, f"参数 {name} 的 description 必须是字符串。", param=name)
    if not isinstance(parameter.required, bool):
        raise ActionDeclarationError(ERROR_INVALID_DECLARATION, f"参数 {name} 的 required 必须是布尔值。", param=name)
    choices = tuple(parameter.choices or ())
    if kind == PARAMETER_TYPE_CHOICE:
        if not choices:
            raise ActionDeclarationError(
                ERROR_INVALID_DECLARATION,
                f"选项参数 {name} 必须提供非空 choices。",
                param=name,
            )
        normalized_choices = []
        for choice in choices:
            value = _json_scalar(choice, field=f"参数 {name} 的 choices", code=ERROR_INVALID_DECLARATION)
            if value is None:
                raise ActionDeclarationError(ERROR_INVALID_DECLARATION, f"参数 {name} 的选项不能为 null。", param=name)
            if any(_same_choice(value, existing) for existing in normalized_choices):
                raise ActionDeclarationError(ERROR_INVALID_DECLARATION, f"参数 {name} 的选项重复。", param=name)
            normalized_choices.append(value)
        choices = tuple(normalized_choices)
    elif choices:
        raise ActionDeclarationError(
            ERROR_INVALID_DECLARATION,
            f"只有 choice 类型参数可以声明 choices（参数 {name}）。",
            param=name,
        )
    minimum = parameter.minimum
    maximum = parameter.maximum
    if kind in (PARAMETER_TYPE_NUMBER, PARAMETER_TYPE_INTEGER):
        bounds = []
        for key, value in (("minimum", minimum), ("maximum", maximum)):
            if value is None:
                bounds.append(None)
                continue
            if isinstance(value, bool) or not isinstance(value, (int, float, np.integer, np.floating)):
                raise ActionDeclarationError(
                    ERROR_INVALID_DECLARATION,
                    f"参数 {name} 的 {key} 必须是数值。",
                    param=name,
                )
            number = float(value)
            if not np.isfinite(number):
                raise ActionDeclarationError(
                    ERROR_INVALID_DECLARATION,
                    f"参数 {name} 的 {key} 必须是有限数值。",
                    param=name,
                )
            bounds.append(number)
        minimum, maximum = bounds
        if minimum is not None and maximum is not None and minimum > maximum:
            raise ActionDeclarationError(
                ERROR_INVALID_DECLARATION,
                f"参数 {name} 的 minimum 不能大于 maximum。",
                param=name,
            )
    elif minimum is not None or maximum is not None:
        raise ActionDeclarationError(
            ERROR_INVALID_DECLARATION,
            f"只有数值/整数参数可以声明 minimum/maximum（参数 {name}）。",
            param=name,
        )
    if parameter.required and parameter.default is not None:
        raise ActionDeclarationError(
            ERROR_INVALID_DECLARATION,
            f"必填参数 {name} 不应同时声明 default。",
            param=name,
        )
    if not parameter.required and parameter.default is None:
        raise ActionDeclarationError(
            ERROR_INVALID_DECLARATION,
            f"可选参数 {name} 必须声明 default。",
            param=name,
        )
    default = parameter.default
    if default is not None:
        try:
            default = _validate_parameter_value(
                ActionParameter(
                    name=name, type=kind, unit=parameter.unit, default=None,
                    minimum=minimum, maximum=maximum, choices=choices,
                    required=parameter.required, description=parameter.description,
                ),
                default,
                error_code=ERROR_INVALID_DECLARATION,
            )
        except PluginActionError as exc:
            details = {key: value for key, value in dict(exc.details).items() if key != "param"}
            raise ActionDeclarationError(
                ERROR_INVALID_DECLARATION,
                f"参数 {name} 的默认值不合法：{exc.message}",
                param=name,
                **details,
            ) from exc
    return ActionParameter(
        name=name,
        type=kind,
        unit=parameter.unit,
        default=default,
        minimum=minimum,
        maximum=maximum,
        choices=choices,
        required=parameter.required,
        description=parameter.description,
    )


def validate_action_declaration(declaration, *, plugin_id: str = "") -> PluginAction:
    """校验并归一化一个动作声明；不合法时抛 ActionDeclarationError。"""
    if isinstance(declaration, PluginAction):
        action_id = declaration.action_id
        inputs = declaration.inputs
        params = declaration.params
        output = declaration.output
        side_effect = declaration.side_effect
        title = declaration.title
        description = declaration.description
    elif isinstance(declaration, Mapping):
        allowed = {
            "action_id", "inputs", "input_kinds", "params", "parameters",
            "output", "output_kind", "side_effect", "side_effects", "title", "description",
        }
        unknown = sorted(str(key) for key in declaration if key not in allowed)
        if unknown:
            raise ActionDeclarationError(
                ERROR_INVALID_DECLARATION,
                f"动作声明含未知字段：{', '.join(unknown)}。",
                fields=unknown,
            )
        action_id = declaration.get("action_id")
        inputs = declaration.get("inputs", declaration.get("input_kinds", (ACTION_KIND_CURVE,)))
        params = declaration.get("params", declaration.get("parameters", ()))
        output = declaration.get("output", declaration.get("output_kind", ACTION_KIND_CURVE))
        side_effect = declaration.get("side_effect")
        if side_effect is None and "side_effects" in declaration:
            raw_effects = declaration.get("side_effects")
            if isinstance(raw_effects, str):
                side_effect = raw_effects
            elif isinstance(raw_effects, (list, tuple)) and raw_effects:
                side_effect = raw_effects[0]
        title = declaration.get("title", "")
        description = declaration.get("description", "")
    else:
        raise ActionDeclarationError(
            ERROR_INVALID_DECLARATION,
            f"动作声明必须是 PluginAction 或映射，收到 {type(declaration).__name__}。",
        )
    if plugin_id and not _ACTION_PLUGIN_ID_RE.fullmatch(str(plugin_id)):
        raise ActionDeclarationError(
            ERROR_INVALID_DECLARATION,
            f"插件 id {plugin_id!r} 不符合动作标识格式。",
            plugin_id=str(plugin_id),
        )
    action_id = str(action_id or "")
    if not _ACTION_LOCAL_ID_RE.fullmatch(action_id):
        raise ActionDeclarationError(
            ERROR_INVALID_ACTION_ID,
            f"动作 id {action_id!r} 只能由小写字母、数字和下划线组成，且以字母开头（1~48 字符），不能含冒号。",
            action_id=action_id,
        )
    if isinstance(inputs, str):
        inputs = (inputs,)
    if not isinstance(inputs, (list, tuple)):
        raise ActionDeclarationError(ERROR_INVALID_DECLARATION, "inputs 必须是输入类型序列。", action_id=action_id)
    input_kinds = []
    for item in inputs:
        kind = str(item or "")
        if kind not in ACTION_KINDS:
            raise ActionDeclarationError(
                ERROR_INVALID_DECLARATION,
                f"动作 {action_id} 声明了不支持的输入类型 {item!r}；可用：{'、'.join(ACTION_KINDS)}。",
                action_id=action_id,
                input_kind=str(item),
            )
        input_kinds.append(kind)
    if not 1 <= len(input_kinds) <= 4:
        raise ActionDeclarationError(
            ERROR_INVALID_DECLARATION,
            f"动作 {action_id} 的输入数量必须在 1~4 之间。",
            action_id=action_id,
        )
    output = str(output or "")
    if output not in ACTION_KINDS:
        raise ActionDeclarationError(
            ERROR_INVALID_DECLARATION,
            f"动作 {action_id} 声明了不支持的输出类型 {output!r}。",
            action_id=action_id,
            output_kind=output,
        )
    side_effect = str(side_effect or "")
    if side_effect not in ACTION_SIDE_EFFECTS:
        raise ActionDeclarationError(
            ERROR_INVALID_DECLARATION,
            f"动作 {action_id} 声明了不支持的副作用 {side_effect!r}；可用：{'、'.join(ACTION_SIDE_EFFECTS)}。",
            action_id=action_id,
            side_effect=side_effect,
        )
    if output in VOLUME_ACTION_KINDS and side_effect != SIDE_EFFECT_WRITES_FILE:
        raise ActionDeclarationError(
            ERROR_INVALID_DECLARATION,
            f"三维/四维结果动作 {action_id} 必须声明 writes_file 副作用（宿主另存 NPZ 并打开）。",
            action_id=action_id,
        )
    if side_effect == SIDE_EFFECT_CREATES_PAGE and output not in PAGE_ACTION_KINDS:
        raise ActionDeclarationError(
            ERROR_INVALID_DECLARATION,
            f"动作 {action_id} 的 creates_page 副作用只适用于一维/曲线组/二维结果。",
            action_id=action_id,
        )
    if side_effect == SIDE_EFFECT_WRITES_FILE and output not in VOLUME_ACTION_KINDS:
        raise ActionDeclarationError(
            ERROR_INVALID_DECLARATION,
            f"动作 {action_id} 的 writes_file 副作用只适用于三维/四维结果。",
            action_id=action_id,
        )
    if isinstance(params, Mapping) or isinstance(params, (str, bytes)):
        raise ActionDeclarationError(ERROR_INVALID_DECLARATION, "params 必须是参数声明序列。", action_id=action_id)
    try:
        raw_params = list(params or ())
    except TypeError as exc:
        raise ActionDeclarationError(ERROR_INVALID_DECLARATION, "params 必须是参数声明序列。", action_id=action_id) from exc
    normalized_params = []
    seen = set()
    for index, raw in enumerate(raw_params):
        parameter = _validate_parameter(_coerce_parameter(raw, index), index)
        if parameter.name in seen:
            raise ActionDeclarationError(
                ERROR_INVALID_DECLARATION,
                f"动作 {action_id} 的参数 {parameter.name} 重复声明。",
                action_id=action_id,
                param=parameter.name,
            )
        seen.add(parameter.name)
        normalized_params.append(parameter)
    if not isinstance(title, str) or not isinstance(description, str):
        raise ActionDeclarationError(ERROR_INVALID_DECLARATION, "title 与 description 必须是字符串。", action_id=action_id)
    return PluginAction(
        action_id=action_id,
        inputs=tuple(input_kinds),
        params=tuple(normalized_params),
        output=output,
        side_effect=side_effect,
        title=title,
        description=description,
    )


def validate_action_parameters(declaration: PluginAction, params) -> Dict[str, Any]:
    """按动作声明校验参数、补齐默认值并返回纯数据字典。"""
    if not isinstance(declaration, PluginAction):
        raise PluginActionError(ERROR_INVALID_DECLARATION, "动作声明无效。")
    if params is None:
        values = {}
    elif isinstance(params, Mapping):
        values = dict(params)
    else:
        raise PluginActionError(ERROR_INVALID_PARAMS, "动作参数必须是字典。")
    declared = {parameter.name: parameter for parameter in declaration.params}
    unknown = sorted(str(key) for key in values if key not in declared)
    if unknown:
        raise PluginActionError(
            ERROR_INVALID_PARAMS,
            f"动作 {declaration.action_id} 不接受未声明的参数：{', '.join(unknown)}。",
            unknown=unknown,
        )
    resolved: Dict[str, Any] = {}
    for parameter in declaration.params:
        if parameter.name in values:
            raw = values[parameter.name]
        elif parameter.required:
            raise PluginActionError(
                ERROR_INVALID_PARAMS,
                f"缺少必填参数 {parameter.name}。",
                param=parameter.name,
                reason="missing",
            )
        else:
            raw = parameter.default
        resolved[parameter.name] = _validate_parameter_value(
            parameter, raw, error_code=ERROR_INVALID_PARAMS
        )
    try:
        json.dumps(resolved, ensure_ascii=False, allow_nan=False)
    except (TypeError, ValueError) as exc:
        raise PluginActionError(ERROR_INVALID_PARAMS, f"动作参数无法序列化：{exc}") from exc
    return resolved


def action_parameters_digest(params) -> str:
    """解析后参数的稳定摘要（用于来源登记与复现）。"""
    text = json.dumps(
        dict(params or {}),
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        allow_nan=False,
    )
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _check_vector_ndim(values, field: str, *, code=ERROR_OUTPUT_WRONG_SHAPE):
    array = np.asarray(values)
    if array.ndim != 1:
        raise NumericOutputError(
            ERROR_OUTPUT_WRONG_SHAPE,
            f"{field} 必须是一维数组，收到形状 {list(array.shape)}。",
            field=field,
            shape=[int(value) for value in array.shape],
        )
    try:
        return np.array(array, dtype=np.float64, copy=True)
    except (TypeError, ValueError) as exc:
        raise NumericOutputError(code, f"{field} 不是数值数组：{exc}", field=field) from exc


def _check_finite(values, error_code: str, message: str, **details):
    array = np.asarray(values)
    if not np.all(np.isfinite(array)):
        bad = int(array.size - np.isfinite(array).sum())
        raise NumericOutputError(error_code, message, non_finite=bad, total=int(array.size), **details)


def _check_monotonic(values, *, axis_role: str, field: str):
    array = np.asarray(values, dtype=np.float64)
    if array.size > 1:
        steps = np.diff(array)
        if not (np.all(steps > 0) or np.all(steps < 0)):
            raise NumericOutputError(
                ERROR_OUTPUT_NON_MONOTONIC,
                f"坐标 {axis_role} 必须严格单调（递增或递减），不能重复或反向。",
                axis=axis_role,
                field=field,
            )


def _check_unit(value, field: str, *, code=ERROR_OUTPUT_INVALID_UNIT) -> str:
    if not isinstance(value, str):
        raise NumericOutputError(code, f"{field} 必须是字符串。", field=field)
    return value


def _check_label(value, field: str, *, allow_empty: bool = True, default=None) -> str:
    if value is None and default is not None:
        value = default
    if not isinstance(value, str):
        raise NumericOutputError(ERROR_OUTPUT_INVALID_LABEL, f"{field} 必须是字符串。", field=field)
    text = str(value)
    if not allow_empty and not text.strip():
        raise NumericOutputError(ERROR_OUTPUT_INVALID_LABEL, f"{field} 不能为空。", field=field)
    return text


def _json_params(value, field: str = "params") -> Dict[str, Any]:
    if value is None:
        return {}
    if not isinstance(value, Mapping):
        raise NumericOutputError(ERROR_OUTPUT_INVALID_PARAMS, f"{field} 必须是字典。", field=field)
    try:
        text = json.dumps(dict(value), ensure_ascii=False, allow_nan=False)
        return json.loads(text)
    except (TypeError, ValueError) as exc:
        raise NumericOutputError(
            ERROR_OUTPUT_INVALID_PARAMS,
            f"{field} 必须是可 JSON 序列化的普通数据：{exc}",
            field=field,
        ) from exc


def _check_output_bytes(arrays, field: str):
    total = sum(int(np.asarray(array).nbytes) for array in arrays)
    if total > MAX_NUMERIC_OUTPUT_BYTES:
        raise NumericOutputError(
            ERROR_OUTPUT_TOO_LARGE,
            f"{field} 占用 {total} 字节，超过上限 {MAX_NUMERIC_OUTPUT_BYTES}。",
            bytes=total,
            limit=MAX_NUMERIC_OUTPUT_BYTES,
        )


def _validate_curve_output(output) -> AnalysisCurve1D:
    if not isinstance(output, AnalysisCurve1D):
        raise NumericOutputError(
            ERROR_OUTPUT_WRONG_KIND,
            f"curve 动作必须返回 AnalysisCurve1D，收到 {type(output).__name__}。",
            expected_kind=ACTION_KIND_CURVE,
            actual=type(output).__name__,
        )
    x = _check_vector_ndim(output.x, "x")
    y = _check_vector_ndim(output.y, "y")
    if x.size == 0 or y.size == 0:
        raise NumericOutputError(ERROR_OUTPUT_EMPTY, "一维曲线结果为空。")
    if x.size != y.size:
        raise NumericOutputError(
            ERROR_OUTPUT_WRONG_SHAPE,
            f"一维曲线 x（{x.size}）与 y（{y.size}）长度不一致。",
            x_size=int(x.size),
            y_size=int(y.size),
        )
    if x.size > MAX_NUMERIC_POINTS:
        raise NumericOutputError(
            ERROR_OUTPUT_TOO_LARGE,
            f"一维曲线点数 {x.size} 超过上限 {MAX_NUMERIC_POINTS}。",
            points=int(x.size),
            limit=MAX_NUMERIC_POINTS,
        )
    _check_finite(x, ERROR_OUTPUT_NON_FINITE_COORDS, "一维曲线 x 坐标含非有限值。", axis="x")
    _check_finite(y, ERROR_OUTPUT_NON_FINITE_VALUES, "一维曲线 y 含非有限值（不允许 NaN 或无穷）。", field="y")
    _check_monotonic(x, axis_role="x", field="x")
    _check_output_bytes((x, y), "一维曲线")
    return AnalysisCurve1D(
        x=read_only_array(x),
        y=read_only_array(y),
        x_label=_check_label(output.x_label, "x_label", default="x"),
        x_unit=_check_unit(output.x_unit, "x_unit"),
        y_label=_check_label(output.y_label, "y_label", default="Intensity"),
        y_unit=_check_unit(output.y_unit, "y_unit"),
        title=_check_label(output.title, "title", default=""),
        params=_json_params(output.params),
    )


def _validate_curves_output(output) -> NumericCurvesResult:
    if not isinstance(output, NumericCurvesResult):
        raise NumericOutputError(
            ERROR_OUTPUT_WRONG_KIND,
            f"curves 动作必须返回 NumericCurvesResult，收到 {type(output).__name__}。",
            expected_kind=ACTION_KIND_CURVES,
            actual=type(output).__name__,
        )
    x = _check_vector_ndim(output.x, "x")
    if x.size < 2:
        raise NumericOutputError(
            ERROR_OUTPUT_WRONG_SHAPE,
            "曲线组 x 坐标至少需要 2 个点。",
            minimum_points=2,
            size=int(x.size),
        )
    if x.size > MAX_NUMERIC_POINTS:
        raise NumericOutputError(
            ERROR_OUTPUT_TOO_LARGE,
            f"曲线组点数 {x.size} 超过上限 {MAX_NUMERIC_POINTS}。",
            points=int(x.size),
            limit=MAX_NUMERIC_POINTS,
        )
    _check_finite(x, ERROR_OUTPUT_NON_FINITE_COORDS, "曲线组 x 坐标含非有限值。", axis="x")
    _check_monotonic(x, axis_role="x", field="x")
    if isinstance(output.series, (str, bytes, Mapping)):
        raise NumericOutputError(ERROR_OUTPUT_WRONG_SHAPE, "曲线组 series 必须是曲线序列。", field="series")
    raw_series = list(output.series or ())
    if not 1 <= len(raw_series) <= MAX_NUMERIC_CURVES:
        raise NumericOutputError(
            ERROR_OUTPUT_WRONG_SHAPE,
            f"曲线组必须包含 1~{MAX_NUMERIC_CURVES} 条曲线，收到 {len(raw_series)} 条。",
            series_count=len(raw_series),
            limit=MAX_NUMERIC_CURVES,
        )
    normalized_series = []
    rows = []
    for index, item in enumerate(raw_series):
        if isinstance(item, NumericCurveSeries):
            label = item.label
            raw_y = item.y
        elif isinstance(item, Mapping):
            label = item.get("label")
            raw_y = item.get("y", item.get("y_data"))
        else:
            raise NumericOutputError(
                ERROR_OUTPUT_WRONG_KIND,
                f"曲线组第 {index + 1} 条曲线必须是 NumericCurveSeries 或映射。",
                index=index,
            )
        label_text = _check_label(label, f"series[{index}].label", default=f"曲线 {index + 1}")
        if not label_text.strip():
            label_text = f"曲线 {index + 1}"
        y = _check_vector_ndim(raw_y, f"series[{index}].y")
        if y.size != x.size:
            raise NumericOutputError(
                ERROR_OUTPUT_WRONG_SHAPE,
                f"曲线组第 {index + 1} 条曲线长度 {y.size} 与 x 长度 {x.size} 不一致。",
                index=index,
                expected_size=int(x.size),
                size=int(y.size),
            )
        _check_finite(
            y,
            ERROR_OUTPUT_NON_FINITE_VALUES,
            f"曲线组第 {index + 1} 条曲线含非有限值（不允许 NaN 或无穷）。",
            field=f"series[{index}].y",
            index=index,
        )
        rows.append(y)
        normalized_series.append(NumericCurveSeries(label=label_text, y=read_only_array(y)))
    stacked = np.stack(rows, axis=0)
    _check_output_bytes((x, stacked), "曲线组")
    return NumericCurvesResult(
        x=read_only_array(x),
        series=tuple(normalized_series),
        x_label=_check_label(output.x_label, "x_label", default="x"),
        x_unit=_check_unit(output.x_unit, "x_unit"),
        y_label=_check_label(output.y_label, "y_label", default="Intensity"),
        y_unit=_check_unit(output.y_unit, "y_unit"),
        title=_check_label(output.title, "title", default=""),
        params=_json_params(output.params),
    )


def _validate_map_output(output) -> NumericMap2D:
    if not isinstance(output, NumericMap2D):
        raise NumericOutputError(
            ERROR_OUTPUT_WRONG_KIND,
            f"map2d 动作必须返回 NumericMap2D，收到 {type(output).__name__}。",
            expected_kind=ACTION_KIND_MAP2D,
            actual=type(output).__name__,
        )
    x = _check_vector_ndim(output.x, "x")
    y = _check_vector_ndim(output.y, "y")
    for name, axis in (("x", x), ("y", y)):
        if axis.size < 2:
            raise NumericOutputError(
                ERROR_OUTPUT_WRONG_SHAPE,
                f"二维结果 {name} 坐标至少需要 2 个点。",
                axis=name,
                minimum_points=2,
                size=int(axis.size),
            )
        if axis.size > MAX_NUMERIC_POINTS:
            raise NumericOutputError(
                ERROR_OUTPUT_TOO_LARGE,
                f"二维结果 {name} 坐标点数 {axis.size} 超过上限 {MAX_NUMERIC_POINTS}。",
                axis=name,
                points=int(axis.size),
                limit=MAX_NUMERIC_POINTS,
            )
    _check_finite(x, ERROR_OUTPUT_NON_FINITE_COORDS, "二维结果 x 坐标含非有限值。", axis="x")
    _check_finite(y, ERROR_OUTPUT_NON_FINITE_COORDS, "二维结果 y 坐标含非有限值。", axis="y")
    _check_monotonic(x, axis_role="x", field="x")
    _check_monotonic(y, axis_role="y", field="y")
    try:
        data = np.asarray(output.data, dtype=np.float64)
    except (TypeError, ValueError) as exc:
        raise NumericOutputError(ERROR_OUTPUT_WRONG_SHAPE, f"二维结果 data 不是数值数组：{exc}", field="data") from exc
    if data.ndim != 2 or data.shape != (x.size, y.size):
        raise NumericOutputError(
            ERROR_OUTPUT_WRONG_SHAPE,
            f"二维结果形状 {list(data.shape)} 与坐标（{x.size}×{y.size}）不一致。",
            shape=[int(value) for value in data.shape],
            expected_shape=[int(x.size), int(y.size)],
        )
    if int(data.size) > MAX_NUMERIC_MAP_CELLS:
        raise NumericOutputError(
            ERROR_OUTPUT_TOO_LARGE,
            f"二维结果单元格数 {data.size} 超过上限 {MAX_NUMERIC_MAP_CELLS}。",
            cells=int(data.size),
            limit=MAX_NUMERIC_MAP_CELLS,
        )
    _check_finite(data, ERROR_OUTPUT_NON_FINITE_VALUES, "二维结果 data 含非有限值（不允许 NaN 或无穷）。", field="data")
    data = np.array(data, dtype=np.float64, copy=True)
    _check_output_bytes((x, y, data), "二维结果")
    return NumericMap2D(
        x=read_only_array(x),
        y=read_only_array(y),
        data=read_only_array(data),
        x_label=_check_label(output.x_label, "x_label", default="x"),
        y_label=_check_label(output.y_label, "y_label", default="y"),
        x_unit=_check_unit(output.x_unit, "x_unit"),
        y_unit=_check_unit(output.y_unit, "y_unit"),
        value_label=_check_label(output.value_label, "value_label", allow_empty=False),
        value_unit=_check_unit(output.value_unit, "value_unit"),
        title=_check_label(output.title, "title", default=""),
        params=_json_params(output.params),
    )


def _validate_volume_output(output, kind: str) -> NumericVolumeResult:
    if not isinstance(output, NumericVolumeResult):
        raise NumericOutputError(
            ERROR_OUTPUT_WRONG_KIND,
            f"{kind} 动作必须返回 NumericVolumeResult，收到 {type(output).__name__}。",
            expected_kind=kind,
            actual=type(output).__name__,
        )
    declared_kind = str(getattr(output, "kind", "") or "")
    if declared_kind and declared_kind != kind:
        raise NumericOutputError(
            ERROR_OUTPUT_WRONG_KIND,
            f"动作声明输出 {kind}，结果却声明为 {declared_kind}。",
            expected_kind=kind,
            actual_kind=declared_kind,
        )
    expected_roles = VOLUME_ROLES_3D if kind == ACTION_KIND_VOLUME3D else VOLUME_ROLES_4D
    if isinstance(output.axes, (str, bytes, Mapping)):
        raise NumericOutputError(ERROR_OUTPUT_INVALID_AXES, "体数据 axes 必须是轴序列。", field="axes")
    raw_axes = list(output.axes or ())
    if len(raw_axes) != len(expected_roles):
        raise NumericOutputError(
            ERROR_OUTPUT_INVALID_AXES,
            f"{kind} 必须给出 {len(expected_roles)} 条轴（{'、'.join(expected_roles)}），收到 {len(raw_axes)} 条。",
            roles=[
                str(getattr(item, "role", item.get("role") if isinstance(item, Mapping) else ""))
                for item in raw_axes
            ],
            expected=list(expected_roles),
        )
    axes = []
    seen_roles = set()
    for index, item in enumerate(raw_axes):
        if isinstance(item, NumericAxis):
            role = item.role
            values = item.values
            label = item.label
            unit = item.unit
            source = item.source
        elif isinstance(item, Mapping):
            role = item.get("role")
            values = item.get("values")
            label = item.get("label", "")
            unit = item.get("unit", "")
            source = item.get("source", SOURCE_FILE)
        else:
            raise NumericOutputError(
                ERROR_OUTPUT_INVALID_AXES,
                f"第 {index + 1} 条轴必须是 NumericAxis 或映射。",
                index=index,
            )
        role_text = str(role or "").strip()
        if role_text not in expected_roles:
            raise NumericOutputError(
                ERROR_OUTPUT_INVALID_AXES,
                f"轴角色 {role_text!r} 不属于 {kind} 的允许角色（{'、'.join(expected_roles)}）。",
                role=role_text,
                expected=list(expected_roles),
            )
        if role_text in seen_roles:
            raise NumericOutputError(ERROR_OUTPUT_INVALID_AXES, f"轴角色 {role_text} 重复。", role=role_text)
        seen_roles.add(role_text)
        if values is None:
            raise NumericOutputError(ERROR_OUTPUT_INVALID_AXES, f"轴 {role_text} 缺少坐标 values。", axis=role_text)
        raw = np.asarray(values)
        if raw.ndim != 1:
            raise NumericOutputError(
                ERROR_OUTPUT_INVALID_AXES,
                f"轴 {role_text} 的坐标必须是一维数组，收到形状 {list(raw.shape)}。",
                axis=role_text,
                shape=[int(value) for value in raw.shape],
            )
        try:
            coordinate = np.array(raw, dtype=np.float64, copy=True)
        except (TypeError, ValueError) as exc:
            raise NumericOutputError(
                ERROR_OUTPUT_INVALID_AXES, f"轴 {role_text} 的坐标不是数值数组：{exc}", axis=role_text
            ) from exc
        if coordinate.size == 0:
            raise NumericOutputError(ERROR_OUTPUT_EMPTY, f"轴 {role_text} 的坐标为空。", axis=role_text)
        _check_finite(
            coordinate,
            ERROR_OUTPUT_NON_FINITE_COORDS,
            f"轴 {role_text} 的坐标含非有限值。",
            axis=role_text,
        )
        _check_monotonic(coordinate, axis_role=role_text, field="values")
        axes.append(
            NumericAxis(
                role=role_text,
                values=read_only_array(coordinate),
                label=_check_label(label, f"axes[{index}].label", default=""),
                unit=_check_unit(unit, f"axes[{index}].unit"),
                source=str(source or SOURCE_FILE),
            )
        )
    if seen_roles != set(expected_roles):
        missing = sorted(set(expected_roles) - seen_roles)
        raise NumericOutputError(
            ERROR_OUTPUT_INVALID_AXES,
            f"{kind} 缺少轴角色：{'、'.join(missing)}。",
            missing=missing,
            expected=list(expected_roles),
        )
    try:
        data = np.asarray(output.data, dtype=np.float64)
    except (TypeError, ValueError) as exc:
        raise NumericOutputError(ERROR_OUTPUT_WRONG_SHAPE, f"体数据 data 不是数值数组：{exc}", field="data") from exc
    expected_shape = tuple(int(axis.values.size) for axis in axes)
    if data.ndim != len(axes) or tuple(int(value) for value in data.shape) != expected_shape:
        raise NumericOutputError(
            ERROR_OUTPUT_WRONG_SHAPE,
            f"体数据形状 {list(data.shape)} 与轴长度 {list(expected_shape)} 不一致。",
            shape=[int(value) for value in data.shape],
            expected_shape=[int(value) for value in expected_shape],
        )
    _check_finite(data, ERROR_OUTPUT_NON_FINITE_VALUES, "体数据 data 含非有限值（不允许 NaN 或无穷）。", field="data")
    data = np.array(data, dtype=np.float64, copy=True)
    _check_output_bytes((data, *[axis.values for axis in axes]), "体数据")
    return NumericVolumeResult(
        data=read_only_array(data),
        axes=tuple(axes),
        kind=kind,
        label=_check_label(output.label, "label", default=""),
        unit=_check_unit(output.unit, "unit"),
        name=_check_label(output.name, "name", default=""),
        title=_check_label(output.title, "title", default=""),
        params=_json_params(output.params),
    )


def validate_numeric_output(output, kind: str):
    """校验数值输出并转成只读的宿主拥有结果；不合格时抛 NumericOutputError。"""
    kind_text = str(kind or "")
    if kind_text == ACTION_KIND_CURVE:
        return _validate_curve_output(output)
    if kind_text == ACTION_KIND_CURVES:
        return _validate_curves_output(output)
    if kind_text == ACTION_KIND_MAP2D:
        return _validate_map_output(output)
    if kind_text == ACTION_KIND_VOLUME3D:
        return _validate_volume_output(output, ACTION_KIND_VOLUME3D)
    if kind_text == ACTION_KIND_VOLUME4D:
        return _validate_volume_output(output, ACTION_KIND_VOLUME4D)
    raise NumericOutputError(
        ERROR_OUTPUT_WRONG_KIND,
        f"未知的输出类型 {kind!r}。",
        expected_kind=kind_text,
    )


def _array_digest(values) -> str:
    array = np.ascontiguousarray(np.asarray(values, dtype=np.float64))
    return hashlib.sha256(array.astype("<f8", copy=False).tobytes(order="C")).hexdigest()


def _array_preview(values) -> list:
    array = np.asarray(values, dtype=np.float64).reshape(-1)
    return [float(value) for value in array[:PREVIEW_VALUES]]


def _axis_summary(axis: NumericAxis, *, size: Optional[int] = None) -> Dict[str, Any]:
    values = np.asarray(axis.values, dtype=np.float64).reshape(-1)
    return {
        "role": str(axis.role),
        "label": str(axis.label or ""),
        "unit": str(axis.unit or ""),
        "source": str(axis.source or SOURCE_INDEX),
        "size": int(values.size if size is None else size),
        "start": float(values[0]) if values.size else None,
        "end": float(values[-1]) if values.size else None,
        "monotonic": True,
    }


def describe_numeric_result(kind: str, result) -> Dict[str, Any]:
    """生成可 JSON 序列化的结果校验摘要（形状、坐标、单位、有限值与摘要）。"""
    kind_text = str(kind or "")
    if kind_text == ACTION_KIND_CURVE:
        data = np.asarray(result.y, dtype=np.float64)
        label, unit = str(result.y_label), str(result.y_unit)
        axes = [
            NumericAxis(
                role="x", values=result.x, label=str(result.x_label),
                unit=str(result.x_unit), source=SOURCE_FILE,
            )
        ]
        series_labels = []
        shape = [int(data.size)]
    elif kind_text == ACTION_KIND_CURVES:
        rows = [np.asarray(item.y, dtype=np.float64) for item in result.series]
        data = np.stack(rows, axis=0)
        label, unit = str(result.y_label), str(result.y_unit)
        axes = [
            NumericAxis(
                role="x", values=result.x, label=str(result.x_label),
                unit=str(result.x_unit), source=SOURCE_FILE,
            )
        ]
        series_labels = [str(item.label) for item in result.series]
        shape = [int(data.shape[0]), int(data.shape[1])]
    elif kind_text == ACTION_KIND_MAP2D:
        data = np.asarray(result.data, dtype=np.float64)
        label, unit = str(result.value_label), str(result.value_unit)
        axes = [
            NumericAxis(
                role="x", values=result.x, label=str(result.x_label),
                unit=str(result.x_unit), source=SOURCE_FILE,
            ),
            NumericAxis(
                role="y", values=result.y, label=str(result.y_label),
                unit=str(result.y_unit), source=SOURCE_FILE,
            ),
        ]
        series_labels = []
        shape = [int(value) for value in data.shape]
    elif kind_text in VOLUME_ACTION_KINDS:
        data = np.asarray(result.data, dtype=np.float64)
        label, unit = str(result.label), str(result.unit)
        axes = list(result.axes)
        series_labels = []
        shape = [int(value) for value in data.shape]
    else:
        raise NumericOutputError(ERROR_OUTPUT_WRONG_KIND, f"未知的输出类型 {kind!r}。")
    finite = int(np.isfinite(data).sum())
    total = int(data.size)
    return {
        "kind": kind_text,
        "shape": shape,
        "axes": [_axis_summary(axis) for axis in axes],
        "series_labels": series_labels,
        "label": label,
        "unit": unit,
        "finite": finite,
        "total": total,
        "missing": int(total - finite),
        "min": float(np.min(data)) if total else None,
        "max": float(np.max(data)) if total else None,
        "values_sha256": _array_digest(data),
        "preview": _array_preview(data),
    }


def validate_and_describe_numeric_output(output, kind: str):
    validated = validate_numeric_output(output, kind)
    return validated, describe_numeric_result(kind, validated)


@dataclass(frozen=True)
class NumericTaskOutcome:
    """数值任务的结果对象（同时挂在 handle.result() 与 handle.outcome 上）。"""

    task_id: str
    status: str
    ok: bool
    code: str = ""
    message: str = ""
    receipt: Mapping[str, Any] = field(default_factory=dict)
    result: Any = None
    details: Mapping[str, Any] = field(default_factory=dict)


_TERMINAL_TASK_STATUSES = ("succeeded", "failed", "cancelled", "timeout")


class NumericTaskHandle:
    """一次宿主管理的数值任务句柄：任务 id、进度、取消与结果 future。"""

    def __init__(
        self,
        *,
        task_id: str,
        plugin_id: str,
        action_id: str,
        plugin_version: str = "",
        binding: Optional[Mapping[str, Any]] = None,
        title: str = "",
        timeout: Optional[float] = None,
        base_receipt: Optional[Mapping[str, Any]] = None,
    ):
        self.task_id = str(task_id)
        self.plugin_id = str(plugin_id)
        self.action_id = str(action_id)
        self.plugin_version = str(plugin_version or "")
        self._binding = copy.deepcopy(dict(binding or {}))
        self.title = str(title or "")
        self.timeout = None if timeout is None else float(timeout)
        self._cancel = CancelToken()
        self._future = concurrent.futures.Future()
        self._lock = threading.Lock()
        self._status = "queued"
        self._progress = 0.0
        self._message = ""
        self._receipt = None
        self._outcome = None
        base = copy.deepcopy(dict(base_receipt or {}))
        base.setdefault("ok", False)
        base.setdefault("status", "queued")
        base.setdefault("code", "")
        base.setdefault("message", "")
        base.setdefault("request_id", "")
        base.setdefault("action_id", self.action_id)
        base.setdefault("plugin_id", self.plugin_id)
        base.setdefault("plugin_version", self.plugin_version)
        base.setdefault("task_id", self.task_id)
        base.setdefault("trial", False)
        base.setdefault("binding", copy.deepcopy(self._binding))
        base.setdefault("validation", None)
        base.setdefault("provenance", None)
        base.setdefault("result", None)
        base.setdefault("details", {})
        self._base_receipt = base

    def _is_terminal_locked(self) -> bool:
        return self._status in _TERMINAL_TASK_STATUSES

    @property
    def binding(self) -> Dict[str, Any]:
        return copy.deepcopy(self._binding)

    @property
    def cancel_token(self) -> CancelToken:
        return self._cancel

    @property
    def cancelled(self) -> bool:
        return bool(self._cancel.cancelled) or self.status in ("cancelled", "timeout")

    @property
    def status(self) -> str:
        with self._lock:
            return self._status

    @property
    def progress(self) -> float:
        with self._lock:
            return float(self._progress)

    @property
    def progress_message(self) -> str:
        with self._lock:
            return self._message

    @property
    def result_future(self):
        """兼容别名：底层 concurrent.futures.Future。"""
        return self._future

    @property
    def future(self):
        return self._future

    @property
    def outcome(self) -> Optional[NumericTaskOutcome]:
        with self._lock:
            return self._outcome

    @property
    def receipt(self) -> Dict[str, Any]:
        with self._lock:
            if self._receipt is not None:
                return copy.deepcopy(self._receipt)
            receipt = copy.deepcopy(self._base_receipt)
            receipt["status"] = self._status
            receipt["progress"] = float(self._progress)
            receipt["progress_message"] = self._message
            return receipt

    def done(self) -> bool:
        with self._lock:
            return self._is_terminal_locked()

    def cancel(self) -> None:
        self._cancel.cancel()

    def report_progress(self, fraction, message: str = "") -> float:
        try:
            value = float(fraction)
        except (TypeError, ValueError):
            return self.progress
        if not np.isfinite(value):
            return self.progress
        value = min(1.0, max(0.0, value))
        with self._lock:
            if self._is_terminal_locked():
                return float(self._progress)
            if value > self._progress:
                self._progress = value
            if message is not None:
                self._message = str(message)
            return float(self._progress)

    def _set_status(self, status: str) -> None:
        with self._lock:
            if not self._is_terminal_locked():
                self._status = str(status)

    def _fail(self, code: str, message: str = "", *, status: str = "failed", details=None) -> bool:
        status_text = str(status or "failed")
        if status_text not in _TERMINAL_TASK_STATUSES or status_text == "succeeded":
            status_text = "failed"
        error_code = str(code or "failed")
        error_message = str(message or error_code)
        error_details = copy.deepcopy(dict(details or {}))
        with self._lock:
            if self._is_terminal_locked():
                return False
            self._status = status_text
            receipt = copy.deepcopy(self._base_receipt)
            receipt.update(
                {
                    "ok": False,
                    "status": status_text,
                    "code": error_code,
                    "message": error_message,
                    "details": copy.deepcopy(error_details),
                }
            )
            self._receipt = receipt
            outcome = NumericTaskOutcome(
                task_id=self.task_id,
                status=status_text,
                ok=False,
                code=error_code,
                message=error_message,
                receipt=copy.deepcopy(receipt),
                result=None,
                details=copy.deepcopy(error_details),
            )
            self._outcome = outcome
        self._future.set_exception(
            NumericTaskError(error_code, error_message, status=status_text, details=error_details)
        )
        return True

    def _succeed(self, receipt: Mapping[str, Any], result) -> bool:
        with self._lock:
            if self._is_terminal_locked():
                return False
            self._status = "succeeded"
            self._progress = 1.0
            final = copy.deepcopy(dict(receipt))
            final.update({"ok": True, "status": "succeeded", "code": "", "message": ""})
            self._receipt = final
            outcome = NumericTaskOutcome(
                task_id=self.task_id,
                status="succeeded",
                ok=True,
                code="",
                message="",
                receipt=copy.deepcopy(final),
                result=result,
                details={},
            )
            self._outcome = outcome
        self._future.set_result(outcome)
        return True

    def add_done_callback(self, callback) -> None:
        self._future.add_done_callback(callback)

    def wait(self, timeout: Optional[float] = None) -> bool:
        done, _pending = concurrent.futures.wait([self._future], timeout=timeout)
        return bool(done)

    def result(self, timeout: Optional[float] = None) -> NumericTaskOutcome:
        return self._future.result(timeout=timeout)

    def __await__(self):
        import asyncio

        return asyncio.wrap_future(self._future).__await__()


class PluginHostV6(PluginHostV5):
    """API 6 宿主：向后兼容旧接口，增加可调用动作与宿主管理的数值任务。"""

    api_version = 6

    @abc.abstractmethod
    def capture_numeric_input(
        self,
        kind: str,
        *,
        source_id: str = "",
        page_id: str = "",
        ranges=None,
        frames=None,
        reference_frames=None,
        output_kind: Optional[str] = None,
    ) -> NumericInput:
        """抓取一份只读数值输入（curve / curves / map2d / volume3d / volume4d）。"""

    @abc.abstractmethod
    def submit_numeric_task(
        self,
        action_id: str,
        inputs,
        params: Optional[Mapping[str, Any]] = None,
        *,
        work=None,
        title: str = "",
        timeout: Optional[float] = None,
        trial: bool = False,
    ) -> NumericTaskHandle:
        """按已声明动作提交一次宿主管理的数值任务，返回句柄。

        inputs 是一个或一组 NumericInput；work 为空时调用插件的
        compute_numeric_action；给出时签名为 work(inputs, params, cancel, progress)。
        """

    @abc.abstractmethod
    def cancel_numeric_task(self, handle: NumericTaskHandle) -> bool:
        """请求取消数值任务；返回是否找到了未结束的任务。"""

    @abc.abstractmethod
    def numeric_task_status(self, handle: NumericTaskHandle) -> Dict[str, Any]:
        """返回任务的 JSON 安全状态摘要（状态、进度、消息、错误码）。"""


class PluginHostV7(PluginHostV6):
    """API 7 宿主：向后兼容旧接口，增加由宿主执行的轴向切片操作。"""

    api_version = 7

    @abc.abstractmethod
    def create_axis_slices(
        self,
        page_id: Optional[str] = None,
        *,
        planes: Sequence[str] = AXIS_SLICE_PLANES,
        show: bool = True,
        trial: bool = False,
    ) -> Dict[str, Any]:
        """由宿主从同一张三维图一次生成 XY / XZ / YZ 切片页，返回 JSON 安全回执。

        ``page_id`` 为空时使用当前页；传入时必须等于当前显示页，且该页属于当前
        活动数据源。不是当前显示页返回 ``not_current_page``；属于非活动数据源返回
        ``inactive_source``。``show=False`` 的后台调用同样只接受当前显示页，要处理
        别的页面需先由用户切过去。当前页不是三维页时返回 ``not_3d_page``。主程序只
        冻结一次来源（裁剪范围、旋转角、帧、时间区间），三张切片都从这一份快照
        构造。``show=True`` 时在工作区视图有空位时打开视图；满六个视图时页面仍
        登记，每项标明未打开视图。``show=False`` 只登记页面，不切当前页也不开视图。
        ``trial=True`` 或宿主识别到正在运行的试用实例（含已安装插件被临时替换试用）
        时与 API 6 一致：不建页、不写文件，回执 trial=True、registered=0，每张切片
        registered=False 且标明未登记。

        回执字段：ok / status / code / message / plugin_id / plugin_version / trial /
        show / source_page_id / source_title / registered / slices / completed_planes /
        failed_planes / details。
        每张切片一项：plane（xy/xz/yz）、page_id、title、view_opened、view_id、
        registered、code、message；顶层拒绝时 slices 与 failed_planes 都会逐项给出原因。
        错误码包括 stale_instance、plugin_not_loaded、undeclared_capability、
        invalid_params、input_unavailable、not_current_page、inactive_source、
        not_3d_page、crop_empty、slice_failed、result_register_failed；过期句柄与
        卸载后的句柄同样返回结构化回执，不抛异常。视图已满时仍保留已生成的切片。
        """
