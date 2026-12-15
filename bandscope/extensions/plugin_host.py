# -*- coding: utf-8 -*-
"""把扩展接进主窗口的适配层。

主程序只在这里认识插件。渲染、页面状态、导出快照这些核心路径只消费
:class:`plugin_api.PluginContext` 与一维倍率，不感知具体插件。

四类能力（计划 §4）分别落在这里：

1. **上下文**：:meth:`PluginSession.build_context` 从渲染上下文取显示方向的
   能量轴、ROI、帧号和显示翻转，交给插件。
2. **面板注册**：:meth:`PluginSession.mount_cards` 把插件面板挂成「渲染控制」
   页里的卡片，宿主负责显隐与生命周期。
3. **效果提交**：:meth:`PluginSession.voxel_multiplier` 把各插件的一维倍率合成、
   校验并对齐到体素索引；三维 alpha 由 ``render_core`` 生成。
4. **状态与刷新**：:meth:`PluginSession.store_page_state` /
   :meth:`restore_page_state` 按页面保存参数，刷新走宿主既有的节流管线。
"""
from __future__ import annotations

import os
import threading
import time
import uuid
import copy
import weakref
from dataclasses import dataclass, replace
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Dict, List, Mapping, Optional

import numpy as np
from PyQt5.QtCore import QCoreApplication, QObject, QTimer, pyqtSlot

from bandscope.extensions.analysis_host import AnalysisTaskRunner, NumericTaskRunner
from bandscope.extensions.api import (
    ACTION_KIND_CURVE,
    ACTION_KIND_CURVES,
    ACTION_KIND_MAP2D,
    ACTION_KIND_VOLUME3D,
    ACTION_KIND_VOLUME4D,
    ACTION_KINDS,
    ANALYSIS_ARRAY_ORDER,
    ANALYSIS_CAPABILITIES,
    AXIS_SLICE_PLANES,
    CAPABILITY_HOST_AXIS_SLICES,
    DEFAULT_NUMERIC_TASK_TIMEOUT,
    ERROR_CANCELLED,
    ERROR_CROP_EMPTY,
    ERROR_INPUT_UNAVAILABLE,
    ERROR_MAX_VIEWS,
    ERROR_NOT_3D_PAGE,
    ERROR_NOT_CURRENT_PAGE,
    ERROR_INACTIVE_SOURCE,
    ERROR_SLICE_FAILED,
    ERROR_INVALID_ACTION_ID,
    ERROR_INVALID_BINDING,
    ERROR_INVALID_DECLARATION,
    ERROR_INVALID_PARAMS,
    ERROR_PLUGIN_ERROR,
    ERROR_PLUGIN_NOT_LOADED,
    ERROR_RESOURCE_LIMIT,
    ERROR_RESULT_REGISTER_FAILED,
    ERROR_STALE_INSTANCE,
    ERROR_TASK_BUSY,
    ERROR_TIMEOUT,
    ERROR_UNDECLARED_CAPABILITY,
    ERROR_UNKNOWN_ACTION,
    ERROR_UNKNOWN_PLUGIN,
    ERROR_WRONG_INPUT_KIND,
    INTRO_CAPABILITIES,
    MAX_INTRO_DURATION,
    MAX_INTRO_POINTS,
    MAX_NUMERIC_INPUT_BYTES,
    MAX_NUMERIC_OUTPUT_BYTES,
    MIN_INTRO_DURATION,
    MIN_INTRO_POINTS,
    MIGRATION_CAPABILITIES,
    PAGE_ACTION_KINDS,
    SIDE_EFFECT_CREATES_PAGE,
    SIDE_EFFECT_READ_ONLY,
    SIDE_EFFECT_WRITES_FILE,
    SOURCE_FILE,
    TRANSITION_CAPABILITIES,
    TRANSITION_KIND_ENTER,
    TRANSITION_KIND_EXIT,
    TRANSITION_KIND_MIGRATE_IN,
    TRANSITION_KIND_MIGRATE_OUT,
    TRANSITION_KINDS,
    VOLUME_ACTION_KINDS,
    VOLUME_ROLES_3D,
    VOLUME_ROLES_4D,
    ActionDeclarationError,
    AnalysisInput2D,
    AnalysisResultError,
    AnalysisTaskHandle,
    AnalysisUnavailable,
    EnergyAxisSpec,
    NumericAxis,
    NumericInput,
    NumericTaskHandle,
    PluginActionError,
    PluginContext,
    PluginError,
    PluginHostV2,
    PluginHostV3,
    PluginHostV5,
    PluginHostV6,
    PluginHostV7,
    VolumeIntroError,
    VolumeIntroSource,
    action_parameters_digest,
    align_multiplier_to_voxels,
    format_action_id,
    parse_action_id,
    read_only_array,
    validate_action_declaration,
    validate_action_parameters,
    validate_analysis_curve,
    validate_and_describe_numeric_output,
    validate_volume_intro_points,
)
from bandscope.app.volume_results import preserve_current_view_requested, suspend_preserve_current_view
from bandscope.extensions.derived_host import DerivedPageController
from bandscope.extensions.plugin_manager import PluginManager
from bandscope.extensions.volume_intro import (
    build_arrival_field,
    build_regrow_arrival_field,
    glide_factor,
    intro_world_positions,
    reindex_display_arrays,
    reveal_factor,
    sample_intro_targets,
    shifted_origin,
    smoothstep01,
    vtk_flat_indices,
)
from bandscope.core.axis_units import resolve_axis_unit

#: 每页插件参数在 ``spec.params`` 里的键。
PAGE_STATE_KEY = "plugins"

#: 插件效果在宿主刷新管线里的失效原因标签。
EFFECT_CAUSE_LABEL = "plugin"

#: 结果页里记录插件分析来源的参数键。
ANALYSIS_PARAMS_KEY = "plugin_analysis"

#: 替换实例时等待目标任务退出的上限（毫秒）。沿用热加载专项的有界取消约定：与
#: ``AnalysisTaskRunner.shutdown`` 的 ``wait_ms`` 一致，宿主不杀线程，超时只报告。
INSTANCE_REPLACE_TIMEOUT_MS = 2000

#: 轮询目标任务是否退出的间隔（毫秒）；等待期间界面保持响应。
INSTANCE_REPLACE_POLL_MS = 20


class _HostBridge(PluginHostV5):
    """交给插件的宿主句柄；只暴露协议允许的动作。

    每个插件拿到的句柄绑定自己的 ``plugin_id`` 与挂载时的实例标识：分析任务的排队
    与限制按插件计，句柄必须知道它在替谁提交；替换实例后旧句柄不再能操作宿主。
    """

    #: 旧桥继承 PluginHostV5；API 4 已移出支持集合，标记与实际上限一致。
    api_version = 5

    def __init__(self, session: "PluginSession", plugin_id: str = "", instance_token: str = ""):
        self._session = session
        self._plugin_id = str(plugin_id or "")
        self._instance_token = str(instance_token or "")

    @property
    def instance_token(self) -> str:
        """挂载时分配的实例标识（宿主内部；插件不应依赖它）。"""
        return self._instance_token

    def _live(self) -> bool:
        """这个句柄是不是仍属于该插件当前可操作宿主的实例。"""
        return self._session._token_is_live(self._plugin_id, self._instance_token)

    # -- v1 -------------------------------------------------------------
    def context(self) -> PluginContext:
        return self._session.current_context()

    def request_refresh(self, *, immediate: bool = False) -> None:
        if not self._live():
            return
        self._session.request_refresh(immediate=immediate)

    def notify(self, message: str, *, level: str = "info") -> None:
        if not self._live():
            return
        self._session.notify(message, level=level)

    # -- v2 -------------------------------------------------------------
    def capture_analysis_input(self) -> AnalysisInput2D:
        return self._session.capture_analysis_input(self._plugin_id)

    def submit_analysis(self, snapshot, work, *, title="", params=None):
        if not self._live():
            return None
        return self._session.submit_analysis(
            self._plugin_id, snapshot, work, title=title, params=params,
            owner=self._instance_token,
        )

    def cancel_analysis(self, handle) -> None:
        if not self._live():
            return
        self._session.cancel_analysis(handle)

    # -- v3 -------------------------------------------------------------
    def defaults(self):
        return self._session.derived_defaults(self._plugin_id)

    def set_defaults(self, values) -> None:
        if not self._live():
            return
        self._session.save_derived_defaults(self._plugin_id, values)

    def current_derived_page(self):
        return self._session.current_derived_page(self._plugin_id)

    def update_current_derived_page(self, params) -> bool:
        if not self._live():
            return False
        return self._session.update_current_derived_page(self._plugin_id, params)

    # -- v4 -------------------------------------------------------------
    def replay_volume_intro(self) -> bool:
        if not self._live():
            return False
        return self._session.replay_volume_intro(self._plugin_id)


class _HostBridgeV6(_HostBridge, PluginHostV6):
    """API 6 插件拿到的宿主句柄：在旧接口上增加动作输入与数值任务。"""

    api_version = 6

    def _require_live(self) -> None:
        if not self._live():
            raise PluginActionError(
                ERROR_STALE_INSTANCE,
                "插件实例已失效，宿主句柄已封口。",
                reason="stale_instance",
            )

    # -- v6 -------------------------------------------------------------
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
    ):
        self._require_live()
        return self._session.capture_numeric_input(
            self._plugin_id,
            kind,
            source_id=source_id,
            page_id=page_id,
            ranges=ranges,
            frames=frames,
            reference_frames=reference_frames,
            output_kind=output_kind,
        )

    def submit_numeric_task(
        self,
        action_id: str,
        inputs,
        params=None,
        *,
        work=None,
        title: str = "",
        timeout=None,
        trial: bool = False,
    ):
        self._require_live()
        return self._session.submit_numeric_task(
            self._plugin_id,
            action_id,
            inputs,
            params,
            work=work,
            title=title,
            timeout=timeout,
            trial=trial,
            owner=self._instance_token,
        )

    def cancel_numeric_task(self, handle) -> bool:
        if not self._live():
            return False
        return self._session.cancel_numeric_task(
            self._plugin_id, handle, owner=self._instance_token
        )

    def numeric_task_status(self, handle):
        return self._session.numeric_task_status(handle)


class _HostBridgeV7(_HostBridgeV6, PluginHostV7):
    """API 7 插件拿到的宿主句柄：在 API 6 能力上增加宿主执行的轴向切片。"""

    api_version = 7

    def create_axis_slices(
        self,
        page_id=None,
        *,
        planes=AXIS_SLICE_PLANES,
        show: bool = True,
        trial: bool = False,
    ):
        # 过期/封口句柄不抛异常，由会话核对所有者后返回结构化回执。
        return self._session.create_axis_slices(
            self._plugin_id,
            page_id,
            planes=planes,
            show=show,
            trial=trial,
            owner=self._instance_token,
        )


def _region_operation(region) -> str:
    """裁剪/擦除记录的操作类型；页面参数里存的是 ``CropSelection.to_dict()``。"""
    if isinstance(region, Mapping):
        return str(region.get("operation") or "")
    return str(getattr(region, "operation", "") or "")


class _AnalysisGateway(QObject):
    """把工作线程的结果带回主线程的接收者。

    信号由工作线程发出；这里是一个主线程里的 QObject，Qt 因此自动用队列连接，
    建结果页等图形操作一定发生在主线程。
    """

    def __init__(self, session: "PluginSession", parent=None):
        super().__init__(parent)
        self._session = session

    @pyqtSlot(object, object)
    def on_succeeded(self, handle, curve) -> None:
        self._session.on_analysis_succeeded(handle, curve)

    @pyqtSlot(object, str)
    def on_failed(self, handle, message) -> None:
        self._session.on_analysis_failed(handle, message)

    @pyqtSlot(object, str)
    def on_cancelled(self, handle, reason) -> None:
        self._session.on_analysis_cancelled(handle, reason)

    @pyqtSlot(str, str)
    def on_busy(self, plugin_id, reason) -> None:
        self._session.on_analysis_busy(plugin_id, reason)


class _NumericGateway(QObject):
    """把数值任务信号带回主线程的接收者。"""

    def __init__(self, session: "PluginSession", parent=None):
        super().__init__(parent)
        self._session = session

    @pyqtSlot(object, object, object)
    def on_succeeded(self, handle, validated, summary) -> None:
        self._session.on_numeric_succeeded(handle, validated, summary)

    @pyqtSlot(object, str, str, object)
    def on_failed(self, handle, code, message, details) -> None:
        self._session._discard_numeric_context(handle)

    @pyqtSlot(object, str)
    def on_cancelled(self, handle, reason) -> None:
        self._session._discard_numeric_context(handle)

    @pyqtSlot(object, str)
    def on_timed_out(self, handle, message) -> None:
        self._session._discard_numeric_context(handle)


#: 入场帧循环的间隔（毫秒）。进度按真实流逝时间算，帧率波动不会改变总时长。
INTRO_FRAME_INTERVAL_MS = 16

#: 逐体素揭示：每个体素从到达起，用这么长的时间线比例淡入到基线不透明度；
#: 粒子落位后也用同样的宽度淡出，粒子与体素因此在同一段时间里交接。
INTRO_REVEAL_WIDTH = 0.06

#: 到达时间随「离最近粒子的距离」最多延后多少（时间线比例）。
INTRO_REVEAL_DISTANCE_TERM = 0.05

#: 基线不透明度高于这个值的体素才参与揭示；其余的本来就看不出来。
INTRO_REVEAL_VISIBLE_THRESHOLD = 0.02

#: 粒子在落位前这段时间里，把不透明度从飞行亮度降到「目标体素的等效不透明度」。
INTRO_SETTLE_SPAN = 0.12

#: 落位亮度校准的上限。粒子落位时的不透明度 = 目标体素的等效不透明度 × 增益；
#: 增益取「全体可见体素的等效不透明度之和 ÷ 粒子目标体素之和」，让蜂群落位后的
#: 总亮度与真实数据体一致：既不比它亮，也不会暗下去再亮回来。
INTRO_LANDING_GAIN_MAX = 8.0

#: 叠加层里单点 alpha 低于这个值就不再画：看不见的粒子不必进显卡。
INTRO_OVERLAY_EPSILON = 0.001

#: 连续这么多帧画得比这个时间慢，就把立方体降级成点精灵（秒）。
INTRO_SLOW_FRAME_SECONDS = 0.05
INTRO_SLOW_FRAME_LIMIT = 3

#: 宿主抽样目标体素的固定种子：同一份数据每次播放的目标完全一致。
INTRO_SAMPLE_SEED = 20240607

#: 每帧耗时只保留最近这么多帧（验收脚本读它判断性能）。
INTRO_FRAME_LOG_LIMIT = 600

#: 超过这个体素数的体数据不播放入场：揭示通道按体素规模再占 8 字节/体素
#: （强度 + 不透明度），外加一份完整基线 4 字节/体素。
INTRO_REVEAL_MAX_VOXELS = 48_000_000

#: 超过这个体素数的体数据不启用显示映射滑移：滑移要在揭示通道之外再留两份
#: 8 字节/体素的显示数组（上一页与新页）。
TRANSITION_MORPH_MAX_VOXELS = 12_000_000

#: 过渡期间每帧耗时的预算（毫秒）：6 万粒子 60 ms、更多粒子 80 ms。超过它就把
#: 映射滑移改成隔帧更新（粒子仍每帧画），整块插值的开销减半。
TRANSITION_MORPH_BUDGET_MS = (60.0, 80.0)

#: 宿主内部的延迟判定标记：装弹时不知道新页，落到新页首帧后再按体素差集分派。
#: 它不属于插件协议，插件的 ``volume_transition_point_count`` 不会收到这个值。
TRANSITION_KIND_AUTO = "auto"

#: 宿主内部的双向过渡：退场与吸回两个方向同一条时间轴播放。
TRANSITION_KIND_BOTH = "both"

#: 双向过渡的主叠加槽（吸回粒子）与第二槽（退场粒子）；与
#: :mod:`bandscope.rendering.volume_intro` 的 ``OVERLAY_NAME`` /
#: ``EXIT_OVERLAY_NAME`` 相同。这里写字符串是为了不在模块导入时拉起 VTK。
TRANSITION_PRIMARY_OVERLAY = "volume_intro_overlay"
TRANSITION_EXIT_OVERLAY = "volume_exit_overlay"

#: 映射滑移的窗口（占过渡进度的比例）。吸回在揭示窗口（0.55 起）之前基本完成，
#: 粒子落位时体素已经是最终亮度；退场贯穿全程。
TRANSITION_GLIDE_WINDOW = {
    TRANSITION_KIND_ENTER: (0.0, 0.6),
    TRANSITION_KIND_EXIT: (0.0, 1.0),
}

#: 双视图定向迁移的总时长裁剪范围（秒）：插件复用退场时长，宿主再夹一次，
#: 太短看不清接力、太长会把两个视图锁在动画里。
MIGRATION_MIN_DURATION = 0.4
MIGRATION_MAX_DURATION = 5.0

#: 两端粒子在全局迁移时间轴上的窗口（0~1）。流出先走、涌入稍晚起步，
#: 视图之间的空隙因此有一小段严格的「零体素」过渡。
MIGRATION_OUT_PHASE = (0.0, 0.55)
MIGRATION_IN_PHASE = (0.12, 0.92)

#: V1 无粒子长回的时间窗口：0.45 之前掏空区严格保持隐藏，随后从缺口边界向内部
#: 平滑长回，到进度 1 与完整基线重合。
MIGRATION_REGROW_WINDOW = (0.45, 1.0)

#: 迁移两端的叠加层槽名：两端各有一套画布 / 叠加层，用独立槽位便于分别清理。
MIGRATION_OUT_OVERLAY = "volume_migration_out_overlay"
MIGRATION_IN_OVERLAY = "volume_migration_in_overlay"


def _intro_particle_fade(progress: float, landing) -> np.ndarray:
    """粒子落位后的淡出系数：落位时刻为 1，经过 INTRO_REVEAL_WIDTH 后为 0。"""
    return 1.0 - reveal_factor(progress, landing, INTRO_REVEAL_WIDTH)


def _intro_landing_settle(progress: float, landing) -> np.ndarray:
    """粒子靠近落位时的「落位程度」：落位前 INTRO_SETTLE_SPAN 起从 0 升到 1。"""
    times = np.asarray(landing)
    return smoothstep01(
        (np.float32(progress) - (times - np.float32(INTRO_SETTLE_SPAN)))
        / np.float32(INTRO_SETTLE_SPAN)
    )


def _mask_on_grid(mask, source_bounds, target_bounds, target_shape):
    """把来源网格上的布尔掩码裁到目标紧凑网格上（只取两者包围盒的交集）。

    裁剪派生页的目标网格在来源网格之内，交集就是整块；兄弟裁剪页的包围盒互不包含，
    交集只覆盖重叠段，落在目标网格外的掩码体素直接忽略——它们本来就不在新页里。
    没有任何交集时返回全 False。
    """
    values = np.asarray(mask, dtype=bool)
    sizes = tuple(int(size) for size in target_shape)
    if values.ndim != 3 or len(sizes) != 3:
        return None
    result = np.zeros(sizes, dtype=bool)
    source_slices = []
    target_slices = []
    for axis in range(3):
        low = max(int(source_bounds[2 * axis]), int(target_bounds[2 * axis]))
        high = min(
            int(source_bounds[2 * axis]) + int(values.shape[axis]),
            int(target_bounds[2 * axis]) + int(sizes[axis]),
        )
        if high <= low:
            return result
        source_slices.append(
            slice(low - int(source_bounds[2 * axis]), high - int(source_bounds[2 * axis]))
        )
        target_slices.append(
            slice(low - int(target_bounds[2 * axis]), high - int(target_bounds[2 * axis]))
        )
    result[tuple(target_slices)] = values[tuple(source_slices)]
    return result


def _intro_equivalent_opacity(alpha, thickness: float, unit_distance: float) -> np.ndarray:
    """体素沿视线方向的等效不透明度。

    体渲染按单位距离累积不透明度：一个边长 ``thickness``、基线不透明度 ``alpha``
    的体素，对一条穿过它的视线贡献 ``1 - (1 - alpha) ** (thickness / unit_distance)``。
    粒子落位后要接成同一个体素，所以用它当粒子落位时的不透明度。
    """
    values = np.clip(np.asarray(alpha, dtype=np.float64), 0.0, 1.0)
    if not np.isfinite(unit_distance) or unit_distance <= 0.0 or thickness <= 0.0:
        return values
    return 1.0 - np.power(1.0 - values, float(thickness) / float(unit_distance))


@dataclass
class _IntroRun:
    """一次入场播放的运行状态；只存在于宿主，插件拿不到。"""

    plugin_id: str
    instance: object
    source: VolumeIntroSource
    duration: float
    #: 动画时钟的起点；预演帧（绑定到达场并画出第一帧）画完之后才赋值。
    started_at: Optional[float]
    scene_token: tuple
    #: 启动时绑定的目标视图：运行期只认这一套，切焦后不再临时读窗口属性。
    view_id: Optional[str] = None
    plotter: Any = None
    volume_session: Any = None
    overlay: Any = None
    cmap: Any = None
    observer_tag: Optional[object] = None
    slow_frames: int = 0
    force_points: bool = False
    #: 逐体素揭示通道；本次入场不播放时为 None。
    reveal: Optional[object] = None
    #: 基线不透明度（VTK 点序）；绑定到达场之后就交给揭示通道，这里释放。
    baseline: Optional[np.ndarray] = None
    #: 宿主抽样的目标体素在 VTK 点序下的平铺下标（取目标体素的基线不透明度用）。
    target_voxel_index: Optional[np.ndarray] = None
    #: 到达场是否已经绑定（第 0 帧拿到落位进度之后）。
    reveal_bound: bool = False
    #: 每个粒子落位时的不透明度（亮度校准之后）与校准增益。
    landing_alpha: Optional[np.ndarray] = None
    landing_gain: float = 1.0
    #: 动画帧的每帧耗时（毫秒）；预演帧的耗时记在 preroll_ms。
    frame_ms: Optional[List[float]] = None
    #: 一次性准备（挂通道、绑定到达场、画预演帧）的耗时（毫秒），不计入每帧耗时。
    preroll_ms: float = 0.0



@dataclass
class _ExitLeg:
    """双向过渡的退场腿：另一侧来源、时长、第二叠加槽与第 0 帧外观。

    吸回腿仍由 :class:`_TransitionRun` 的 ``source`` / ``reveal`` / ``overlay`` 承载，
    退场腿单独一份状态：两条腿共用同一个定时器与观察者，但各自按自己的时长推进。
    """

    source: VolumeIntroSource
    duration: float
    overlay: Any = None
    name: str = "volume_exit_overlay"
    #: 目标体素在上一页显示数组上的颜色坐标与 alpha（退场第 0 帧的外观）。
    particle_out: Optional[np.ndarray] = None
    #: 退场第 0 帧每个粒子的不透明度（按被去掉体素的等效不透明度校准）。
    alpha0: Optional[np.ndarray] = None
    gain: float = 1.0
    done: bool = False


@dataclass
class _TransitionRun:
    """一次体数据过渡（退场 / 吸回 / 双向）的运行状态；只存在于宿主，插件拿不到。"""

    plugin_id: str
    instance: object
    source: VolumeIntroSource
    #: 方向：``"exit"``（退场）或 ``"enter"``（吸回）。
    kind: str
    duration: float
    started_at: Optional[float]
    scene_token: tuple
    #: 启动时绑定的目标视图：运行期只认这一套，切焦后不再临时读窗口属性。
    view_id: Optional[str] = None
    plotter: Any = None
    volume_session: Any = None
    overlay: Any = None
    cmap: Any = None
    observer_tag: Optional[object] = None
    slow_frames: int = 0
    force_points: bool = False
    #: 逐体素揭示通道；只有吸回才挂，退场为 None。
    reveal: Optional[object] = None
    baseline: Optional[np.ndarray] = None
    target_voxel_index: Optional[np.ndarray] = None
    #: 吸回时一开始不可见的体素（VTK 点序的布尔掩码）。
    hidden: Optional[np.ndarray] = None
    reveal_bound: bool = False
    landing_alpha: Optional[np.ndarray] = None
    landing_gain: float = 1.0
    frame_ms: Optional[List[float]] = None
    preroll_ms: float = 0.0
    #: 显示映射滑移是否已经挂上揭示通道，以及它的窗口。
    morph_active: bool = False
    glide_window: tuple = (0.0, 1.0)
    #: 目标体素在上一页显示数组上的颜色坐标与 alpha（退场第 0 帧的外观）。
    particle_out: Optional[np.ndarray] = None
    #: 退场第 0 帧每个粒子的不透明度（按被去掉体素的等效不透明度校准）与增益。
    exit_alpha0: Optional[np.ndarray] = None
    exit_gain: float = 1.0
    #: 滑移的更新步长（1 = 每帧；2 = 隔帧）与已经写过的帧数。
    morph_stride: int = 1
    morph_frames: int = 0
    #: 双向过渡的退场腿；单向过渡为 None，此时 ``source`` 就是本次方向。
    exit_leg: Optional[_ExitLeg] = None
    #: 双向过渡里吸回腿自己的时长；单向过渡为 0（使用 ``duration``）。
    enter_duration: float = 0.0
    #: 双向过渡里吸回腿是否已经完成（显示已恢复基线，只剩退场粒子）。
    enter_done: bool = False


@dataclass
class _MigrationRun:
    """一次双视图定向迁移的运行状态：V1 流出 + 无粒子长回、V2 空白涌入点亮。

    两端各有一套渲染面 / 体渲染会话 / 叠加层 / 揭示通道；单个定时器按同一条
    全局时间轴推进，任一端失败或被打断都成对收尾。
    """

    plugin_id: str
    instance: object
    source_out: VolumeIntroSource
    source_in: VolumeIntroSource
    duration: float
    #: 动画时钟的起点；预演帧（掏空 V1、隐藏 V2、绑定到达场）画完之后才赋值。
    started_at: Optional[float]
    scene_token_out: tuple
    scene_token_in: tuple
    view_id_out: Optional[str] = None
    view_id_in: Optional[str] = None
    plotter_out: Any = None
    plotter_in: Any = None
    volume_out: Any = None
    volume_in: Any = None
    overlay_out: Any = None
    overlay_in: Any = None
    cmap_out: Any = None
    cmap_in: Any = None
    #: V1 的逐体素揭示通道承载无粒子长回；V2 的通道承载涌入点亮。
    reveal_out: Any = None
    reveal_in: Any = None
    #: V2 揭示通道的基线不透明度；绑定到达场之后释放。
    baseline_in: Optional[np.ndarray] = None
    #: 两端抽样体素在各自 VTK 点序下的平铺下标。
    target_voxel_index_out: Optional[np.ndarray] = None
    target_voxel_index_in: Optional[np.ndarray] = None
    #: 流出第 0 帧每个粒子的不透明度（按被掏空体素的等效不透明度校准）与增益。
    out_alpha0: Optional[np.ndarray] = None
    out_gain: float = 1.0
    #: V2 粒子落位时的不透明度与校准增益。
    landing_alpha: Optional[np.ndarray] = None
    landing_gain: float = 1.0
    #: V2 到达场是否已绑定（预演帧拿到第 0 帧落位进度之后）。
    reveal_in_bound: bool = False
    out_done: bool = False
    observer_out_tag: Optional[object] = None
    observer_in_tag: Optional[object] = None
    frame_ms: Optional[List[float]] = None
    preroll_ms: float = 0.0
    force_points: bool = False
    #: 复用 :meth:`PluginSession._intro_landing_alpha` 的字段：它按 ``source`` /
    #: ``volume_session`` / ``target_voxel_index`` 校准 V2 的落位亮度。
    source: Any = None
    volume_session: Any = None

    @property
    def target_voxel_index(self) -> Optional[np.ndarray]:
        """V2 抽样体素在 VTK 点序下的平铺下标（落位亮度校准读取的别名）。"""
        return self.target_voxel_index_in


@dataclass
class _InstanceSlot:
    """一次挂载的实例归属；标识只在宿主内部使用，插件拿不到。"""

    plugin_id: str
    token: str
    instance: object
    #: 替换开始后封口：旧入口不再能操作宿主，晚到信号按失效边界丢弃。
    sealed: bool = False


_UNLOAD = object()


@dataclass
class InstanceReplacement:
    """一次实例替换的进度（宿主内部入口 :meth:`PluginSession.replace_instance` 的返回值）。"""

    plugin_id: str
    #: ``pending``（等旧任务退出）/ ``completed`` / ``timeout`` / ``failed`` / ``rejected``。
    state: str = "pending"
    message: str = ""
    old_token: str = ""
    new_token: str = ""
    #: 等待旧任务退出的截止时刻（``time.monotonic()``）。
    deadline: float = 0.0
    candidate: object = None


class _LazyVolumeReader:
    """宿主持有的惰性体数据窗口读取器；每次调用只复制一个块。"""

    def __init__(self, data, roles, ranges, shape, frames=None):
        self._data = data
        self.roles = tuple(str(role) for role in roles)
        self._ranges = {
            str(role): (int(pair[0]), int(pair[1]))
            for role, pair in dict(ranges or {}).items()
        }
        self.shape = tuple(int(value) for value in shape)
        self.dtype = np.asarray(data).dtype
        self._frames = (
            None
            if frames is None
            else np.asarray([int(frame) for frame in frames], dtype=np.int64)
        )

    def read(self, axis_role, start, stop):
        role_text = None if axis_role is None else str(axis_role)
        if role_text is not None and role_text not in self.roles:
            raise PluginActionError(
                ERROR_INVALID_BINDING,
                f"未知的块轴 {role_text!r}。",
                axis=role_text,
                roles=list(self.roles),
            )
        begin = end = None
        expected = list(self.shape)
        slices = []
        for position, role in enumerate(self.roles):
            if role == "T":
                if self._frames is None:
                    raise PluginActionError(
                        ERROR_INVALID_BINDING, "四维体数据缺少扫描帧。", axis=role
                    )
                slices.append(self._frames)
                continue
            low, high = self._ranges[role]
            if role_text is not None and role == role_text:
                try:
                    begin, end = int(start), int(stop)
                except (TypeError, ValueError) as exc:
                    raise PluginActionError(
                        ERROR_INVALID_BINDING, "分块下标必须是整数。", axis=role
                    ) from exc
                local_size = high - low + 1
                if begin < 0 or end < begin or end >= local_size:
                    raise PluginActionError(
                        ERROR_INVALID_BINDING,
                        f"分块下标 {begin}~{end} 超出轴 {role} 的窗口范围 0~{local_size - 1}。",
                        axis=role,
                        start=begin,
                        stop=end,
                        size=local_size,
                    )
                slices.append(slice(low + begin, low + end + 1))
                expected[position] = end - begin + 1
            else:
                slices.append(slice(low, high + 1))
        if role_text == "T":
            t_position = self.roles.index("T")
            expected[t_position] = int(self.shape[t_position])
        try:
            block = np.asarray(self._data[tuple(slices)])
        except Exception as exc:
            raise PluginActionError(
                ERROR_INPUT_UNAVAILABLE,
                f"读取体数据分块失败：{type(exc).__name__}: {exc}",
                axis=role_text,
            ) from exc
        if tuple(int(value) for value in block.shape) != tuple(expected):
            raise PluginActionError(
                ERROR_INPUT_UNAVAILABLE,
                "体数据分块形状与轴窗口不一致。",
                axis=role_text,
                shape=[int(value) for value in block.shape],
                expected=list(expected),
            )
        result = np.array(block, copy=True)
        result.setflags(write=False)
        return result


class PluginSession:
    """一个主窗口对应一个会话。"""

    def __init__(
        self,
        window,
        *,
        manager: Optional[PluginManager] = None,
        intro_overlay=None,
    ):
        self.window = window
        self.manager = manager or PluginManager()
        #: 测试注入的入场叠加层；只在与当前目标画布一致时复用。
        self._intro_overlay = intro_overlay
        #: 按 plotter 懒创建的入场叠加层：一个画布一份，绝不跨画布复用。
        #: 键是 ``id(plotter)``，值同时保存 plotter 引用，防止对象释放后 id 复用误命中。
        self._plotter_overlays: Dict[int, tuple] = {}
        self._intro: Optional[_IntroRun] = None
        self._intro_timer: Optional[QTimer] = None
        #: 正在播放的体数据过渡（退场 / 吸回）与它的帧定时器。
        self._transition: Optional[_TransitionRun] = None
        self._transition_timer: Optional[QTimer] = None
        #: 正在播放的双视图定向迁移（V1 流出 + V2 涌入）与它唯一的帧定时器。
        self._migration: Optional[_MigrationRun] = None
        self._migration_timer: Optional[QTimer] = None
        self.host = _HostBridge(self)
        self._hosts: Dict[str, _HostBridge] = {"": self.host}
        self._context = PluginContext()
        self._cards: Dict[str, object] = {}
        self._analysis_cards: Dict[str, object] = {}
        self._settings_panels: Dict[str, object] = {}
        self._failed: Dict[str, str] = {}
        #: 每次挂载的实例归属（按插件 ID）；句柄、任务、卡片与设置面板都按它核对所有者。
        self._slots: Dict[str, _InstanceSlot] = {}
        #: 已封口、等待任务退出的旧实例（按插件 ID）。
        self._retired: Dict[str, _InstanceSlot] = {}
        #: 等待旧任务退出的替换（按插件 ID）。
        self._replacements: Dict[str, InstanceReplacement] = {}
        self._unloading = set()
        self._closing = False
        self._replace_timer: Optional[QTimer] = None
        #: task_id -> 提交它的实例标识。
        self._task_owners: Dict[str, str] = {}
        #: plugin_id -> 卡片所属的实例标识。
        self._card_tokens: Dict[str, str] = {}
        #: plugin_id -> 设置面板所属的实例标识。
        self._settings_panel_tokens: Dict[str, str] = {}
        #: 打开着的设置对话框（弱引用）：``id(对话框) -> (plugin_id, 弱引用)``。
        self._settings_dialogs: Dict[int, tuple] = {}
        #: 最近一次挂卡片用的外观页；替换实例时沿用它。
        self._page_render = None
        #: 分析卡片当前的显隐目标；替换后新卡片沿用。
        self._analysis_cards_visible = False
        # 派生结果（API 3）：冻结来源、同步计算、默认值与结果页归属都由它协调。
        self._derived = DerivedPageController(self)
        # 分析任务：快照只留在宿主手里，结果页也由宿主创建。
        self._snapshots: Dict[str, AnalysisInput2D] = {}
        self._analysis_runner = AnalysisTaskRunner()
        self._analysis_gateway = _AnalysisGateway(self)
        self._analysis_runner.succeeded.connect(self._analysis_gateway.on_succeeded)
        self._analysis_runner.failed.connect(self._analysis_gateway.on_failed)
        self._analysis_runner.cancelled.connect(self._analysis_gateway.on_cancelled)
        self._analysis_runner.busy.connect(self._analysis_gateway.on_busy)
        # API 6 数值任务：进度、取消与超时由 NumericTaskRunner 管理；成功结果回到主线程登记。
        self._numeric_runner = NumericTaskRunner()
        self._numeric_gateway = _NumericGateway(self)
        self._numeric_runner.succeeded.connect(self._numeric_gateway.on_succeeded)
        self._numeric_runner.failed.connect(self._numeric_gateway.on_failed)
        self._numeric_runner.cancelled.connect(self._numeric_gateway.on_cancelled)
        self._numeric_runner.timed_out.connect(self._numeric_gateway.on_timed_out)
        self._numeric_contexts: Dict[str, Dict[str, Any]] = {}
        self._numeric_owners: Dict[str, str] = {}
        #: 关联的试用管理器（按会话登记）；宿主据此识别已安装插件的试用实例。
        self._trial_managers: list = []

    # ------------------------------------------------------------------
    # 生命周期
    # ------------------------------------------------------------------
    def startup(self) -> None:
        """Qt 与宿主接口就绪后调用：先执行待卸载，再加载扩展。"""
        self.manager.startup()

    def shutdown(self) -> None:
        """实例释放只由 PluginManager 的统一入口执行，恰好一次。"""
        if self._closing:
            return
        self._closing = True
        self._stop_replace_timer()
        self._replacements.clear()
        self._unloading.clear()
        for slot in self._slots.values():
            slot.sealed = True
        self.cancel_all_overlays()
        self._cards.clear()
        self._analysis_cards.clear()
        self._settings_panels.clear()
        self._snapshots.clear()
        self._analysis_runner.shutdown()
        self._numeric_runner.shutdown()
        self._numeric_contexts.clear()
        self._numeric_owners.clear()
        self._finish_shutdown()

    def _finish_shutdown(self):
        # 有界等待超时后仍在运行的工作函数可能还会相对导入。等它真正退出后
        # 再在 GUI 线程释放实例及模块，绝不在工作线程拆 Qt 面板。
        if any(
            self._analysis_runner.owner_active(slot.token)
            or self._numeric_runner.owner_active(slot.token)
            for slot in self._slots.values()
        ):
            QTimer.singleShot(100, self._finish_shutdown)
            return
        # 仍在退出的旧实例：先摘下记录再释放，仍然恰好一次。
        for plugin_id, slot in list(self._retired.items()):
            self.manager.retire_instance(plugin_id, slot.instance)
            self.manager.release_retired(slot.instance)
        self._retired.clear()
        self._slots.clear()
        self._hosts.clear()
        self._task_owners.clear()
        self._card_tokens.clear()
        self._settings_panel_tokens.clear()
        self._settings_dialogs.clear()
        self.manager.shutdown()

    def register_trial_manager(self, manager) -> None:
        """登记本会话关联的试用管理器，供宿主判定试用副作用。"""
        if manager is not None and manager not in self._trial_managers:
            self._trial_managers.append(manager)

    def unregister_trial_manager(self, manager) -> None:
        try:
            self._trial_managers.remove(manager)
        except ValueError:
            pass

    def plugin_in_trial(self, plugin_id: str) -> bool:
        """当前窗口是否有该插件正在运行的试用实例（由 TrialManager 判定）。"""
        key = str(plugin_id or "")
        if not key:
            return False
        for trial_manager in list(self._trial_managers):
            checker = getattr(trial_manager, "is_trial_active", None)
            if not callable(checker):
                continue
            try:
                if checker(key):
                    return True
            except Exception:
                continue
        return False

    def host_for(self, plugin_id: str) -> _HostBridge:
        """按插件取宿主句柄；句柄知道自己在替哪个实例提交分析任务。"""
        key = str(plugin_id or "")
        if not key:
            return self.host
        slot = self._slot_for(key)
        token = slot.token if slot is not None else ""
        bridge = self._hosts.get(key)
        if bridge is None or bridge.instance_token != token or (
            token and not isinstance(bridge, self._bridge_class(key))
        ):
            bridge = self._new_bridge(key, token)
            self._hosts[key] = bridge
        return bridge

    def _bridge_class(self, plugin_id: str):
        """按清单接口版本分派宿主句柄：API 7 拿 V7，API 6 拿 V6，旧 API 保持原句柄。"""
        record = self.manager.record(str(plugin_id or ""))
        manifest = getattr(record, "manifest", None) if record is not None else None
        if manifest is None:
            return _HostBridge
        try:
            api_version = int(getattr(manifest, "api_version", 0) or 0)
        except (TypeError, ValueError):
            api_version = 0
        if api_version >= 7:
            return _HostBridgeV7
        return _HostBridgeV6 if api_version >= 6 else _HostBridge

    def _new_bridge(self, plugin_id: str, token: str = ""):
        return self._bridge_class(plugin_id)(self, str(plugin_id or ""), str(token or ""))

    # ------------------------------------------------------------------
    # 实例归属
    # ------------------------------------------------------------------
    def _slot_for(self, plugin_id: str) -> Optional[_InstanceSlot]:
        """该插件记录上当前实例的归属；没有运行实例时返回 None。

        记录上的实例换了对象（不是经替换入口）就重新分配标识：标识跟的是「这一次挂载」。
        """
        key = str(plugin_id or "")
        record = self.manager.record(key)
        instance = getattr(record, "instance", None) if record is not None else None
        if instance is None:
            return None
        slot = self._slots.get(key)
        if slot is None or slot.instance is not instance:
            slot = _InstanceSlot(key, uuid.uuid4().hex, instance)
            self._slots[key] = slot
        return slot

    def _current_token(self, plugin_id: str) -> str:
        """该插件当前可操作宿主的实例标识；封口或未运行时为空串。"""
        key = str(plugin_id or "")
        slot = self._slot_for(key)
        if slot is None or slot.sealed:
            return ""
        return slot.token

    def _token_is_live(self, plugin_id: str, token: str) -> bool:
        """句柄 / 任务 / 面板的所有者是不是该插件当前可操作宿主的实例。"""
        key = str(plugin_id or "")
        if not key:
            return True  # 默认句柄不绑定实例。
        return bool(token) and self._current_token(key) == token

    def instance_token(self, plugin_id: str) -> str:
        """该插件当前实例的标识（宿主内部；没有可操作实例时为空串）。"""
        return self._current_token(str(plugin_id or ""))

    def plugin_lifecycle(self, plugin_id: str) -> tuple:
        """``(状态, 可展示的原因)``：running / replacing / exiting / not_running。"""
        key = str(plugin_id or "")
        if key in self._replacements:
            return "replacing", "正在等待分析任务退出，随后卸载。" if key in self._unloading else "插件正在替换实例。"
        if key in self._retired:
            return "exiting", "插件仍在退出：上一个分析任务还没有结束。"
        record = self.manager.record(key)
        if record is None or record.instance is None:
            return "not_running", str(getattr(record, "load_error", "") or "插件当前没有加载。")
        return "running", ""

    def record_is_open(self, record) -> bool:
        """这条记录是不是一个可操作宿主的已加载实例（替换 / 退出期间不算）。"""
        if record is None or not getattr(record, "ready", False):
            return False
        key = str(record.plugin_id)
        return key not in self._replacements and key not in self._retired

    # ------------------------------------------------------------------
    # 能力 1：上下文
    # ------------------------------------------------------------------
    def current_context(self) -> PluginContext:
        return self._context

    def build_context(self, window, render_context) -> PluginContext:
        """按当前渲染上下文生成插件上下文；不触发任何渲染。"""
        spec = window.left_workspace.current_spec() or window.left_workspace.home_spec()
        view = str((render_context or {}).get("view") or "")
        axis = self._energy_axis(window, render_context) if view == "3d" else None
        frame_index = None
        frame_label = ""
        try:
            frame_index = int(window.timeline_bar.slider_time.value())
            describe = getattr(window, "_scan_frame_description", window._current_delay_text)
            frame_label = str(describe(frame_index))
        except Exception:
            frame_index = None

        context = PluginContext(
            page_id=str(getattr(spec, "page_id", "") or ""),
            page_title=str(getattr(spec, "title", "") or ""),
            view=view,
            energy=axis,
            frame_index=frame_index,
            frame_label=frame_label,
            display_e_flip=self._e_flip(window),
            roi_label=self._roi_label(axis),
            scan_axis=(
                window._scan_axis_spec(frame_index, spec=spec)
                if hasattr(window, "_scan_axis_spec") else None
            ),
        )
        self._context = context
        return context

    @staticmethod
    def _e_flip(window) -> bool:
        try:
            return bool(window.timeline_bar.switch_flip.isChecked())
        except Exception:
            return False

    @staticmethod
    def _roi_label(axis) -> str:
        if axis is None:
            return ""
        low, high = axis.roi_range
        return f"{min(low, high):.5g} ~ {max(low, high):.5g} {axis.display_unit}".strip()

    def _energy_axis(self, window, render_context) -> Optional[EnergyAxisSpec]:
        """显示方向的完整能量轴 + 当前 ROI 的能量范围。

        倍率始终定义在**完整**能量轴上：compact ROI 只是截取，不重新拉伸。
        """
        if not render_context:
            return None
        coords = render_context.get("coords") or {}
        values = coords.get("E")
        true_values = self._true_energy_axis(window)
        if values is None or true_values is None:
            return None
        values = np.asarray(values, dtype=np.float64).reshape(-1)
        if values.size == 0:
            return None

        bounds = render_context.get("data_bounds")
        if bounds is not None and len(bounds) >= 6:
            start, stop = int(bounds[4]), int(bounds[5])
            start = max(0, min(start, true_values.size - 1))
            stop = max(start, min(stop, true_values.size - 1))
            roi = (float(true_values[start]), float(true_values[stop]))
        else:
            roi = (float(np.min(values)), float(np.max(values)))

        source, unit = self._energy_meta(window)
        return EnergyAxisSpec(
            values=values,
            unit=unit,
            source=source,
            roi_range=roi,
            full_range=(float(np.min(true_values)), float(np.max(true_values))),
        )

    @staticmethod
    def _true_energy_axis(window) -> Optional[np.ndarray]:
        """未经显示翻转的能量轴：体素索引到能量的唯一权威映射。"""
        try:
            values = window.core.coords.get("E")
        except Exception:
            values = None
        if values is None:
            return None
        array = np.asarray(values, dtype=np.float64).reshape(-1)
        return array if array.size else None

    @staticmethod
    def _energy_meta(window):
        """能量轴的单位元数据；只如实转述，缺单位不猜。"""
        core = getattr(window, "core", None)
        sources = dict(getattr(core, "coord_sources", {}) or {})
        units = dict(getattr(core, "coord_units", {}) or {})
        if str(sources.get("E", "index")) != SOURCE_FILE:
            return "index", None
        raw_unit = units.get("E")
        unit = str(raw_unit).strip() if raw_unit else ""
        return SOURCE_FILE, (unit or None)

    def notify_context(self, context: PluginContext) -> None:
        """把上下文交给每个插件；单个插件出错不影响其它插件与渲染。"""
        if self._intro is not None and getattr(context, "view", "") != "3d":
            # 离开三维视图：叠加层没有落点，立即结束并恢复体素可见性。
            self.cancel_volume_intro()
        if self._transition is not None and getattr(context, "view", "") != "3d":
            # 过渡同样只在主三维视图里有落点。
            self.cancel_volume_transition()
        for record in self.manager.ready_plugins():
            try:
                record.instance.on_context_changed(context)
            except Exception as exc:
                self._failed[record.plugin_id] = f"{type(exc).__name__}: {exc}"

    # ------------------------------------------------------------------
    # 能力 3：效果提交
    # ------------------------------------------------------------------
    def voxel_multiplier(
        self,
        context: PluginContext,
        render_context,
        *,
        stride: int = 1,
    ):
        """合成各插件的倍率并对齐到渲染体素的能量轴。

        返回 ``None`` 表示不使用任何效果（未安装插件、当前不是 3D、没有插件
        提交倍率，或所有插件都选择不参与）。
        """
        records = self.manager.ready_plugins()
        if not records or context.energy is None or context.view != "3d":
            return None

        combined = None
        for record in records:
            try:
                vector = record.instance.opacity_multiplier(context)
            except Exception as exc:
                self._failed[record.plugin_id] = f"{type(exc).__name__}: {exc}"
                continue
            if vector is None:
                continue
            values = np.asarray(vector, dtype=np.float64).reshape(-1)
            if values.size != context.energy.values.size:
                self._failed[record.plugin_id] = (
                    f"倍率长度 {values.size} 与能量轴 {context.energy.values.size} 不一致，已忽略。"
                )
                continue
            if not np.all(np.isfinite(values)):
                values = np.nan_to_num(values, nan=0.0, posinf=0.0, neginf=0.0)
            values = np.maximum(values, 0.0)
            combined = values if combined is None else np.maximum(combined, values)

        if combined is None:
            return None

        bounds = render_context.get("data_bounds") if render_context else None
        e_bounds = (int(bounds[4]), int(bounds[5])) if bounds is not None and len(bounds) >= 6 else None
        try:
            # 插件拿到的能量轴始终是原始排列（E 翻转只镜像画面），倍率与体素
            # 一一对应，不需要再按显示方向倒序。
            aligned = align_multiplier_to_voxels(
                combined,
                flipped=False,
                e_bounds=e_bounds,
                stride=int(stride),
            )
        except ValueError as exc:
            self._failed["__align__"] = str(exc)
            return None
        return aligned

    # ------------------------------------------------------------------
    # 能力 2：面板注册
    # ------------------------------------------------------------------
    def mount_cards(self, page_render) -> None:
        """把每个可用插件的面板挂到「渲染控制」页；失败只提示，不影响界面。

        实例化与面板初始化全部成功之后才向登记表回报健康（``last_good``）；
        面板创建或挂载失败时立即释放实例并记录失败候选，等重启后由用户
        「重试加载」或「恢复上一版本」。
        """
        self._page_render = page_render
        for record in self.manager.ready_plugins():
            if record.plugin_id in self._cards:
                continue
            if self.is_analysis_plugin(record):
                # 分析插件使用单独的卡片登记，面板只在二维结果页显示；这里跳过，
                # 避免同一插件在外观页挂出两份面板。
                continue
            if self._derived.is_derived_plugin(record):
                # 派生结果插件（API 3）的面板只出现在插件管理里，不挂 3D 卡片。
                continue
            message = self._mount_record(record, page_render, analysis_visible=False)
            if message:
                self._failed[record.plugin_id] = message
                self.manager.report_init_failure(record, message)
            else:
                self.manager.mark_healthy(record.plugin_id)

    def _mount_record(self, record, page_render, *, analysis_visible: bool) -> str:
        """给一条已加载的记录建面板并挂卡片；成功返回空串，失败返回可展示的原因。

        面板按能力只挂一份：分析插件挂分析卡片（只在二维结果页显示），派生结果插件
        只在插件管理里出现，其余挂外观卡片。挂载失败时回收挂了一半的卡片与面板。
        """
        plugin_id = record.plugin_id
        analysis = self.is_analysis_plugin(record)
        prefix = "分析" if analysis else ""
        try:
            panel = record.instance.create_panel(self.host_for(plugin_id))
        except Exception as exc:
            return f"{prefix}面板创建失败：{type(exc).__name__}: {exc}"
        if panel is None:
            # 返回无面板是合法插件，允许成功。
            return ""
        title = str(getattr(record.manifest, "name", "") or plugin_id)
        try:
            card = page_render.mount_extension_card(plugin_id, title, panel)
            if analysis:
                page_render.set_extension_card_visible(
                    plugin_id, bool(analysis_visible), animate=False
                )
        except Exception as exc:
            self._remove_mounted_card(page_render, plugin_id)
            self._discard_panel(panel)
            return f"{prefix}面板挂载失败：{type(exc).__name__}: {exc}"
        if analysis:
            self._analysis_cards[plugin_id] = card
        else:
            self._cards[plugin_id] = card
        self._card_tokens[plugin_id] = self._current_token(plugin_id)
        return ""

    @staticmethod
    def _remove_mounted_card(page_render, plugin_id: str) -> None:
        try:
            page_render.remove_extension_card(str(plugin_id))
        except Exception:
            pass

    @staticmethod
    def _discard_panel(panel) -> None:
        try:
            panel.setParent(None)
            panel.deleteLater()
        except Exception:
            pass

    def set_cards_visible(self, visible: bool, *, animate: bool = True) -> None:
        for plugin_id, card in self._cards.items():
            try:
                self.window.page_render.set_extension_card_visible(
                    plugin_id, visible, animate=animate
                )
            except Exception:
                pass

    def card_ids(self) -> List[str]:
        return list(self._cards)

    # ------------------------------------------------------------------
    # 能力 4：状态与刷新
    # ------------------------------------------------------------------
    def store_page_state(self, spec) -> None:
        if spec is None or not self.manager.records:
            return
        payload = dict(spec.params.get(PAGE_STATE_KEY) or {})
        for record in self.manager.plugins():
            if record.instance is None:
                continue
            try:
                state = record.instance.export_state()
            except Exception:
                continue
            if state:
                payload[record.plugin_id] = state
        if payload:
            spec.params[PAGE_STATE_KEY] = payload

    def restore_page_state(self, spec) -> None:
        """恢复该页参数；没有记录时保持当前内存状态（不重置已有设置）。"""
        if spec is None:
            return
        payload = spec.params.get(PAGE_STATE_KEY) or {}
        for record in self.manager.plugins():
            if record.instance is None:
                continue
            state = payload.get(record.plugin_id)
            if not state:
                continue
            try:
                record.instance.restore_state(state)
            except Exception as exc:
                self._failed[record.plugin_id] = f"参数恢复失败：{type(exc).__name__}: {exc}"

    def export_panel_state(self) -> Dict[str, object]:
        """导出各插件面板的当前参数（切源前调用，按数据源保存）。"""
        payload: Dict[str, object] = {}
        for record in self.manager.plugins():
            if record.instance is None:
                continue
            try:
                state = record.instance.export_state()
            except Exception:
                continue
            if state:
                payload[record.plugin_id] = state
        return payload

    def restore_panel_state(self, payload) -> None:
        """恢复某个数据源的面板参数；没有记录的新源必须回到默认状态。

        这里只动面板状态：已提交的分析任务继续执行，由分析网关按来源与处理
        代次决定归属（切换数据源不等于取消分析）。
        """
        payload = payload or {}
        for record in self.manager.plugins():
            if record.instance is None:
                continue
            state = payload.get(record.plugin_id)
            try:
                if state:
                    record.instance.restore_state(state)
                else:
                    # 缺少记录时不能沿用上一份数据的峰位等设置。
                    record.instance.reset_for_new_data()
            except Exception as exc:
                self._failed[record.plugin_id] = (
                    f"面板参数恢复失败：{type(exc).__name__}: {exc}"
                )

    def reset_panel_state(self) -> None:
        """只重置插件面板参数，不取消已提交的分析、不作废派生缓存。"""
        self.cancel_volume_intro()
        self.cancel_volume_transition()
        for record in self.manager.plugins():
            if record.instance is None:
                continue
            try:
                record.instance.reset_for_new_data()
            except Exception:
                pass

    def reset_for_new_data(self) -> None:
        """加载新的数据文件：清空与旧数据绑定的峰位，并作废进行中的分析。"""
        # 旧数据上的入场动画不能带到新数据上。
        self.cancel_volume_intro()
        self.cancel_volume_transition()
        self.cancel_volume_migration()
        # 先取消：正在跑的任务会在检查点退出，晚到的结果也会被数据代次核对丢弃。
        self._analysis_runner.cancel_all()
        self._numeric_runner.cancel_all()
        # 派生结果按冻结来源重算，新数据下旧来源与缓存一律作废。
        self._derived.clear_cache()
        self.reset_panel_state()

    # ------------------------------------------------------------------
    # 能力 5：分析（API 2）
    # ------------------------------------------------------------------
    @staticmethod
    def is_analysis_plugin(record) -> bool:
        """是否声明了完整的分析能力（三项缺一不可）。"""
        manifest = getattr(record, "manifest", None)
        capabilities = set(getattr(manifest, "capabilities", ()) or ())
        return set(ANALYSIS_CAPABILITIES).issubset(capabilities)

    @staticmethod
    def _analysis_unavailable(spec, context) -> str:
        """能不能分析；能则返回空串，不能则返回可展示的原因。"""
        if spec is None:
            return "当前没有可分析的页面。"
        if context is None:
            return "当前页还没有完成的计算结果，请等计算完成后重试。"
        if context.get("view") != "2d":
            return "分析只支持二维数值结果页；当前页不是二维结果。"
        if context.get("crop_empty"):
            return "当前裁剪范围内没有有效数据。"
        if any(_region_operation(region) == "erase" for region in (spec.params.get("crop_regions") or ())):
            # 擦除把数据打成 NaN 掩膜，形状还在但已经不是矩形结果；首版不支持。
            return "首版分析不支持带擦除区域的结果，请改用矩形裁剪后的二维结果。"
        return ""

    @staticmethod
    def _display_orientation(data, x_values, y_values, context, window):
        """把二维快照对齐到画面方向，仅应用用户主动开启的 E 轴翻转。"""
        slice_info = context.get("slice_info") or {}
        try:
            slice_axis = int(slice_info.get("axis", -1))
        except (TypeError, ValueError):
            slice_axis = -1
        if slice_axis not in (0, 1) or not PluginSession._e_flip(window):
            return data, x_values, y_values
        result = np.flip(np.array(data, dtype=np.float64, copy=True), axis=1)
        y_values = np.asarray(y_values, dtype=np.float64)[::-1]
        return result, x_values, y_values

    @staticmethod
    def _slice_axis(values, low, high, length: int):
        """按页面记录的逻辑区间从坐标数组中取出与结果维度等长的一段。"""
        if values is None:
            return None
        array = np.asarray(values, dtype=np.float64).reshape(-1)
        try:
            start = max(0, int(low if low is not None else 0))
            stop = int(high) if high is not None else length - 1
        except (TypeError, ValueError):
            return None
        stop = min(stop, array.size - 1)
        if stop < start:
            return None
        sliced = array[start : stop + 1]
        return sliced if sliced.size == length else None

    @staticmethod
    def _coordinate_meta(window, key: str):
        """坐标键对应的单位元数据；只如实转述，缺单位不猜。

        时间轴例外：来源没声明单位时按 fs 转述（``core.axis_units`` 的约定）。
        """
        core = getattr(window, "core", None)
        sources = dict(getattr(core, "coord_sources", {}) or {})
        units = dict(getattr(core, "coord_units", {}) or {})
        if str(sources.get(key, "index")) != SOURCE_FILE:
            return "index", None
        return SOURCE_FILE, (resolve_axis_unit(key, units.get(key)) or None)

    @staticmethod
    def _current_frame(window):
        try:
            index = int(window.timeline_bar.slider_time.value())
            describe = getattr(window, "_scan_frame_description", window._current_delay_text)
            return index, str(describe(index))
        except Exception:
            return None, ""

    def capture_analysis_input(self, plugin_id: str) -> AnalysisInput2D:
        """抓取当前二维结果的只读快照。

        只接受**已完成**的精确结果：预览中、计算未完成、非二维页，以及带擦除
        区域的裁空状态都会抛出 :class:`AnalysisUnavailable`，原因直接面向用户。
        """
        window = self.window
        spec = window.left_workspace.current_spec() or window.left_workspace.home_spec()
        context = getattr(window, "current_render_context", None)
        reason = self._analysis_unavailable(spec, context)
        if reason:
            raise AnalysisUnavailable(reason)
        if not getattr(window, "_render_exact_ready", False):
            raise AnalysisUnavailable("当前结果正在计算中，请等计算完成后重试。")

        data = np.asarray(context.get("data"), dtype=np.float64)
        if data.ndim != 2 or data.size == 0:
            raise AnalysisUnavailable("当前结果不是二维数组，无法分析。")
        coords = context.get("coords") or {}
        plot_axes = context.get("plot_axes") or {}
        bounds = context.get("plot_logical_bounds") or {}
        x_key = str(plot_axes.get("x_key") or "")
        y_key = str(plot_axes.get("y_key") or "")
        x_values = self._slice_axis(
            coords.get(x_key), bounds.get("x_low"), bounds.get("x_up"), data.shape[0]
        )
        y_values = self._slice_axis(
            coords.get(y_key), bounds.get("y_low"), bounds.get("y_up"), data.shape[1]
        )
        if x_values is None or y_values is None:
            raise AnalysisUnavailable("坐标与结果维度不一致，无法生成可分析的快照。")
        # 与画面一致：默认保留原始索引方向；E 翻转开关生效时，快照数组与
        # 坐标一起镜像，``data[i, j]`` 仍对应 ``(x[i], y[j])``。
        data, x_values, y_values = self._display_orientation(
            data, x_values, y_values, context, window,
        )

        _, x_unit = self._coordinate_meta(window, x_key)
        _, y_unit = self._coordinate_meta(window, y_key)
        frame_index, frame_label = self._current_frame(window)
        slice_info = dict(context.get("slice_info") or {})
        snapshot = AnalysisInput2D(
            plugin_id=str(plugin_id or ""),
            page_id=str(spec.page_id),
            page_title=str(spec.title),
            snapshot_id=uuid.uuid4().hex,
            data_generation=int(getattr(window, "shared_denoise_version", 0) or 0),
            # 复制成任务独占的只读缓冲区：插件改不动，也不必自己再复制一份。
            data=read_only_array(data),
            x=read_only_array(x_values),
            y=read_only_array(y_values),
            x_label=str(plot_axes.get("x_label") or x_key or "x"),
            x_unit=str(x_unit or ""),
            y_label=str(plot_axes.get("y_label") or y_key or "y"),
            y_unit=str(y_unit or ""),
            title=str(spec.title),
            frame_index=frame_index,
            frame_label=frame_label,
            roi_label=str(slice_info.get("title_override") or ""),
            scope_id=str(getattr(spec, "data_scope_id", "full") or "full"),
            source={
                "page_kind": str(spec.page_kind),
                "scope_label": str(spec.params.get("data_scope_label") or ""),
                "plot_logical_bounds": dict(bounds),
                "slice_info": slice_info,
                "data_order": ANALYSIS_ARRAY_ORDER,
            },
            scan_axis=(
                window._scan_axis_spec(frame_index, spec=spec)
                if hasattr(window, "_scan_axis_spec") else None
            ),
        )
        if getattr(window.__dict__.get("core"), "source_identity", None) is not None:
            window._persist_active_page_state()
            try:
                snapshot.source["recipe_id"] = window._freeze_recipe_page(spec, verify_source=False)
            except (ValueError, OSError) as exc:
                raise AnalysisUnavailable(f"无法冻结原始数据来源：{exc}") from exc
        return snapshot

    def submit_analysis(self, plugin_id, snapshot, work, *, title="", params=None, owner=None):
        """提交一次后台分析；忙碌时提示用户并返回 None。

        ``owner`` 是提交它的实例标识：句柄总是带上自己的标识，封口后的旧句柄直接被
        拒绝；宿主内部不带标识的调用按当前实例登记。
        """
        key = str(plugin_id or "")
        if owner is None:
            token = self._current_token(key)
        else:
            token = str(owner or "")
            if not self._token_is_live(key, token):
                return None
        if not isinstance(snapshot, AnalysisInput2D):
            self.notify("分析快照无效，请重新抓取后再提交。", level="warning")
            return None
        handle = self._analysis_runner.submit(
            key, snapshot, work, title=title, params=params, owner=token
        )
        if handle is not None:
            self._snapshots[handle.task_id] = snapshot
            self.__dict__.setdefault("_recipe_submissions", {})[handle.task_id] = copy.deepcopy(dict(params or {}))
            self.__dict__.setdefault("_task_owners", {})[handle.task_id] = token
        return handle

    def cancel_analysis(self, handle) -> None:
        self._analysis_runner.cancel(handle)

    def cancel_page_analysis(self, page_id: str) -> int:
        """来源页关闭时取消它名下的分析任务。"""
        return self._analysis_runner.cancel_page(str(page_id))

    # -- 任务回调（均在主线程） -------------------------------------------
    def on_analysis_busy(self, plugin_id, reason) -> None:
        self.notify(f"插件「{plugin_id}」暂时不能提交分析：{reason}", level="warning")

    def _begin_task_callback(self, handle):
        """三种任务信号的统一入口：取走任务自己的记录并核对归属。

        返回 ``(快照, 提交参数, 所有者标识, 是否已失效)``。失效信号只清理它自己的
        快照与提交记录，不建页、不报错、不写诊断、不通知插件。
        """
        task_id = str(getattr(handle, "task_id", "") or "")
        snapshot = self._snapshots.pop(task_id, None)
        submitted = self.__dict__.setdefault("_recipe_submissions", {}).pop(task_id, {})
        owner = self.__dict__.setdefault("_task_owners", {}).pop(task_id, None)
        plugin_id = str(getattr(handle, "plugin_id", "") or "")
        stale = owner is not None and owner != self._current_token(plugin_id)
        return snapshot, submitted, owner, stale

    def on_analysis_failed(self, handle, message) -> None:
        _snapshot, _submitted, owner, stale = self._begin_task_callback(handle)
        if stale:
            return
        self._fail_task(handle, message, owner)

    def _fail_task(self, handle, message, owner) -> None:
        self._failed[str(getattr(handle, "plugin_id", ""))] = f"分析失败：{message}"
        self.notify(f"分析任务失败：{message}", level="error")
        self._notify_plugin_task(handle, "failed", message, owner=owner)

    def on_analysis_cancelled(self, handle, reason) -> None:
        _snapshot, _submitted, owner, stale = self._begin_task_callback(handle)
        if stale:
            return
        self._notify_plugin_task(handle, "cancelled", reason, owner=owner)

    def _notify_plugin_task(self, handle, status: str, detail: str = "", *, owner=None) -> None:
        """把任务结束通知回插件；插件回调出错不影响别的插件。

        带所有者标识时再核对一次：失效实例的信号不会打到接替它的新实例上。
        """
        plugin_id = str(getattr(handle, "plugin_id", ""))
        if owner is not None and not self._token_is_live(plugin_id, owner):
            return
        record = self.manager.record(plugin_id)
        instance = getattr(record, "instance", None) if record is not None else None
        if instance is None:
            return
        try:
            instance.on_analysis_finished(handle, status, detail)
        except Exception as exc:
            self._failed[plugin_id] = f"分析回调失败：{type(exc).__name__}: {exc}"

    def on_analysis_succeeded(self, handle, curve) -> None:
        """主线程收结果：核对归属 → 校验 → 核对来源 → 建结果页（不切换当前页）。"""
        snapshot, submitted, owner, stale = self._begin_task_callback(handle)
        if stale or snapshot is None:
            return
        try:
            validated = validate_analysis_curve(curve)
        except AnalysisResultError as exc:
            self._fail_task(handle, str(exc), owner)
            return
        window = self.window
        if self._result_is_stale(snapshot):
            self._notify_plugin_task(handle, "cancelled", "数据已更新，结果已作废。", owner=owner)
            return
        manager = self._source_manager(window)
        owner = manager.session_for_page(snapshot.page_id) if manager is not None else None
        if manager is not None and owner is None:
            # 来源页所属的数据源已关闭：结果没有归属，直接丢弃。
            self._notify_plugin_task(handle, "cancelled", "来源页已关闭，结果已丢弃。", owner=owner)
            return
        if owner is not None and not manager.is_active(owner.session_id):
            # 结果登记回提交时所属的工作区；用户正在看别的数据就不抢焦点。
            source_spec = window._session_page_by_id(owner, snapshot.page_id)
        else:
            source_spec = window.left_workspace.page_by_id(snapshot.page_id)
        if source_spec is None:
            # 来源页已关闭：结果没有归属，直接丢弃。
            self._notify_plugin_task(handle, "cancelled", "来源页已关闭，结果已丢弃。", owner=owner)
            return
        title = validated.title or f"{snapshot.page_title} 分析曲线"
        params = {
            "curve_kind": "plugin_curve",
            ANALYSIS_PARAMS_KEY: {
                "plugin_id": snapshot.plugin_id,
                "plugin_version": self._plugin_version(snapshot.plugin_id),
                "task_id": str(getattr(handle, "task_id", "")),
                "snapshot_id": snapshot.snapshot_id,
                "data_generation": snapshot.data_generation,
                "source_page_id": snapshot.page_id,
                "source_title": source_spec.title,
                "source_description": snapshot.describe(),
                "scope_id": snapshot.scope_id,
                "params": dict(validated.params),
                "submitted_params": submitted,
                "source_recipe_id": snapshot.source.get("recipe_id"),
            },
            # 展示与导出都走宿主既有的 1D 路径，直接存标准曲线快照。
            "base_curve": {
                "recipe_id": snapshot.source.get("recipe_id"),
                "curve_kind": "plugin_curve",
                "title": title,
                "source_title": source_spec.title,
                "label": title,
                "xlabel": validated.x_axis_label(),
                "x_data": np.asarray(validated.x, dtype=float).tolist(),
                "y_data": np.asarray(validated.y, dtype=float).tolist(),
            },
        }
        try:
            window.add_plugin_result_page(
                title=title,
                source_page_id=snapshot.page_id,
                source_title=source_spec.title,
                data_scope_id=snapshot.scope_id,
                params=params,
            )
        except Exception as exc:
            self._failed[snapshot.plugin_id] = f"结果页创建失败：{type(exc).__name__}: {exc}"
            self._notify_plugin_task(handle, "failed", "结果页创建失败。", owner=owner)
            return
        self._notify_plugin_task(handle, "succeeded", owner=owner)

    def _plugin_version(self, plugin_id: str) -> str:
        record = self.manager.record(plugin_id)
        if record is None:
            return ""
        return str(record.running_version or record.version or "")

    @staticmethod
    def _source_manager(window):
        """主窗口的多数据源管理器；测试替身用 ``__new__`` 构造时只能查字典。"""
        payload = getattr(window, "__dict__", None)
        return payload.get("source_manager") if isinstance(payload, dict) else None

    def _result_is_stale(self, snapshot: AnalysisInput2D) -> bool:
        """完成回调再次核对数据代次：加载新数据后过期结果一律丢弃。

        代次按**任务所属的数据源**核对：切源不会让仍在执行的分析作废，源被关闭
        或该源又加载了新的处理结果才算过期。退出应用时不必在这里判断：
        ``shutdown()`` 会先清掉所有快照，晚到的结果找不到归属，自然被丢弃。
        """
        window = self.window
        manager = self._source_manager(window)
        if manager is None:
            current = int(getattr(window, "shared_denoise_version", 0) or 0)
            return current != int(snapshot.data_generation)
        owner = manager.session_for_page(snapshot.page_id)
        if owner is None:
            return True
        current = window._session_denoise_generation(owner)
        return int(current or 0) != int(snapshot.data_generation)

    # ------------------------------------------------------------------
    # 可调用动作与数值任务（API 6）
    # ------------------------------------------------------------------
    @staticmethod
    def _numeric_error_receipt(
        code, message, *, action_id="", request_id="", trial=False, details=None,
        binding=None, plugin_id="", plugin_version="", status="rejected",
    ):
        action_text = str(action_id or "")
        plugin_text = str(plugin_id or "")
        local_text = ""
        if action_text:
            try:
                parsed_plugin, parsed_action = parse_action_id(action_text)
                plugin_text = plugin_text or parsed_plugin
                local_text = parsed_action
            except PluginActionError:
                local_text = ""
        return {
            "ok": False,
            "status": str(status or "rejected"),
            "code": str(code or "invalid_request"),
            "message": str(message or code or "失败"),
            "request_id": str(request_id or ""),
            "action_id": action_text,
            "plugin_id": plugin_text,
            "plugin_action_id": local_text,
            "plugin_version": str(plugin_version or ""),
            "task_id": "",
            "trial": bool(trial),
            "binding": copy.deepcopy(binding) if binding is not None else None,
            "validation": None,
            "provenance": None,
            "result": None,
            "details": copy.deepcopy(dict(details or {})),
        }

    @staticmethod
    def _public_action(plugin_id, declaration, plugin_version):
        full = format_action_id(plugin_id, declaration.action_id)
        return {
            "action_id": full,
            "plugin_id": str(plugin_id),
            "plugin_action_id": str(declaration.action_id),
            "plugin_version": str(plugin_version or ""),
            "title": str(declaration.title or declaration.action_id),
            "description": str(declaration.description or ""),
            "input_kinds": list(declaration.inputs),
            "parameters": [parameter.to_mapping() for parameter in declaration.params],
            "output_kind": str(declaration.output),
            "side_effect": str(declaration.side_effect),
        }

    def _declared_actions_for_record(self, record):
        declarations = {}
        invalid = {}
        manifest = getattr(record, "manifest", None)
        instance = getattr(record, "instance", None)
        if manifest is None and instance is not None:
            manifest = getattr(instance, "manifest", None)
        try:
            api_version = int(getattr(manifest, "api_version", 0) or 0)
        except (TypeError, ValueError):
            api_version = 0
        if api_version < 6 or instance is None:
            return declarations, invalid, ""
        method = getattr(instance, "numeric_actions", None)
        if not callable(method):
            return declarations, invalid, ""
        try:
            raw = method()
            if raw is None:
                raw = ()
            raw_items = list(raw)
        except Exception as exc:
            return declarations, invalid, f"读取动作声明失败：{type(exc).__name__}: {exc}"
        for item in raw_items:
            candidate_id = ""
            if isinstance(item, Mapping):
                candidate_id = str(item.get("action_id") or "")
            else:
                candidate_id = str(getattr(item, "action_id", "") or "")
            try:
                declaration = validate_action_declaration(item, plugin_id=str(record.plugin_id))
            except PluginActionError as exc:
                if candidate_id:
                    invalid[candidate_id] = exc.message
                else:
                    invalid[""] = exc.message
                continue
            if declaration.action_id in declarations or declaration.action_id in invalid:
                declarations.pop(declaration.action_id, None)
                invalid[declaration.action_id] = f"动作 id {declaration.action_id} 重复声明或前一条声明无效。"
                continue
            declarations[declaration.action_id] = declaration
        return declarations, invalid, ""

    def _resolve_numeric_action(self, action_id):
        plugin_id, local_id = parse_action_id(action_id)
        full_id = f"plugin:{plugin_id}:{local_id}"
        record = self.manager.record(plugin_id)
        if record is None:
            raise PluginActionError(
                ERROR_UNKNOWN_PLUGIN,
                f"找不到插件 {plugin_id!r}。",
                plugin_id=plugin_id,
                action_id=full_id,
            )
        instance = getattr(record, "instance", None)
        manifest = getattr(record, "manifest", None)
        if manifest is None and instance is not None:
            manifest = getattr(instance, "manifest", None)
        try:
            api_version = int(getattr(manifest, "api_version", 0) or 0)
        except (TypeError, ValueError):
            api_version = 0
        open_record = False
        try:
            open_record = bool(getattr(record, "ready", False)) and instance is not None and self.record_is_open(record)
        except Exception:
            open_record = False
        if not open_record:
            kind, detail = self.plugin_lifecycle(plugin_id)
            message = detail or str(getattr(record, "load_error", "") or f"插件 {plugin_id!r} 当前没有加载。")
            raise PluginActionError(
                ERROR_PLUGIN_NOT_LOADED,
                message,
                plugin_id=plugin_id,
                action_id=full_id,
                state=kind,
            )
        if api_version < 6:
            raise PluginActionError(
                ERROR_UNDECLARED_CAPABILITY,
                f"插件 {plugin_id!r} 的接口版本为 {api_version}，没有声明 API 6 可调用动作能力。",
                plugin_id=plugin_id,
                action_id=full_id,
                api_version=api_version,
            )
        declarations, invalid, error = self._declared_actions_for_record(record)
        if error:
            raise PluginActionError(
                ERROR_INVALID_DECLARATION, error, plugin_id=plugin_id, action_id=full_id
            )
        if local_id in declarations:
            declaration = declarations[local_id]
        elif local_id in invalid:
            raise PluginActionError(
                ERROR_INVALID_DECLARATION,
                invalid[local_id],
                plugin_id=plugin_id,
                action_id=full_id,
            )
        else:
            raise PluginActionError(
                ERROR_UNKNOWN_ACTION,
                f"插件 {plugin_id!r} 没有声明动作 {local_id!r}。",
                plugin_id=plugin_id,
                action_id=full_id,
            )
        slot = self._slot_for(plugin_id)
        token = slot.token if slot is not None and not slot.sealed else ""
        if not token or not self._token_is_live(plugin_id, token):
            raise PluginActionError(
                ERROR_STALE_INSTANCE,
                "插件实例已失效，请使用当前实例。",
                plugin_id=plugin_id,
                action_id=full_id,
                reason="stale_instance",
            )
        return {
            "plugin_id": plugin_id,
            "local_action_id": local_id,
            "action_id": full_id,
            "record": record,
            "instance": instance,
            "instance_token": token,
            "declaration": declaration,
            "plugin_version": self._plugin_version(plugin_id),
            "api_version": api_version,
        }

    def list_actions(self):
        """已加载 API 6 插件公开且通过校验的动作声明（JSON 安全列表）。"""
        actions = []
        try:
            records = sorted(self.manager.ready_plugins(), key=lambda item: str(item.plugin_id))
        except Exception:
            records = []
        for record in records:
            if not self.record_is_open(record):
                continue
            manifest = getattr(record, "manifest", None) or getattr(
                getattr(record, "instance", None), "manifest", None
            )
            try:
                api_version = int(getattr(manifest, "api_version", 0) or 0)
            except (TypeError, ValueError):
                api_version = 0
            if api_version < 6:
                continue
            declarations, _invalid, error = self._declared_actions_for_record(record)
            if error:
                continue
            version = self._plugin_version(record.plugin_id)
            for local_id in sorted(declarations):
                try:
                    actions.append(
                        self._public_action(record.plugin_id, declarations[local_id], version)
                    )
                except PluginActionError:
                    continue
        actions.sort(key=lambda item: item["action_id"])
        return actions

    def describe_action(self, action_id: str):
        """返回一个动作的公开声明，或带具体错误码的缺口。"""
        try:
            ctx = self._resolve_numeric_action(action_id)
        except PluginActionError as exc:
            return {
                "ok": False,
                "code": exc.code,
                "message": exc.message,
                "details": copy.deepcopy(exc.details),
                "action_id": str(action_id or ""),
            }
        return {
            "ok": True,
            "action": self._public_action(ctx["plugin_id"], ctx["declaration"], ctx["plugin_version"]),
        }

    def run_action(
        self,
        action_id: str,
        source_id: str = "",
        page_id: str = "",
        params: Optional[Mapping[str, Any]] = None,
        *,
        trial: bool = False,
        request_id: str = "",
        ranges=None,
        frames=None,
        reference_frames=None,
        timeout: Optional[float] = None,
    ):
        """按插件 id + 动作 id 分派一次已声明动作，返回 JSON 安全回执。"""
        raw_action_id = str(action_id or "")
        keep_user_view = suspend_preserve_current_view()
        try:
            ctx = self._resolve_numeric_action(action_id)
        except PluginActionError as exc:
            return self._numeric_error_receipt(
                exc.code,
                exc.message,
                action_id=raw_action_id,
                request_id=request_id,
                trial=trial,
                details=exc.details,
            )
        full_id = ctx["action_id"]
        declaration = ctx["declaration"]
        try:
            if len(declaration.inputs) != 1:
                raise PluginActionError(
                    ERROR_WRONG_INPUT_KIND,
                    f"动作 {full_id} 声明了 {len(declaration.inputs)} 个输入；run_action 只绑定一个来源或页面输入。",
                    input_count=len(declaration.inputs),
                )
            resolved_params = validate_action_parameters(declaration, params)
            numeric_input = self.capture_numeric_input(
                ctx["plugin_id"],
                declaration.inputs[0],
                source_id=source_id,
                page_id=page_id,
                ranges=ranges,
                frames=frames,
                reference_frames=reference_frames,
                output_kind=declaration.output,
            )
            handle = self._start_numeric_action(
                ctx,
                [numeric_input],
                resolved_params,
                trial=bool(trial),
                request_id=str(request_id or ""),
                timeout=timeout,
                work=None,
                keep_user_view=keep_user_view,
            )
        except PluginActionError as exc:
            return self._numeric_error_receipt(
                exc.code,
                exc.message,
                action_id=full_id,
                request_id=request_id,
                trial=trial,
                details=exc.details,
                plugin_id=ctx["plugin_id"],
                plugin_version=ctx["plugin_version"],
            )
        except Exception as exc:
            return self._numeric_error_receipt(
                ERROR_PLUGIN_ERROR,
                f"{type(exc).__name__}: {exc}",
                action_id=full_id,
                request_id=request_id,
                trial=trial,
                details={"type": type(exc).__name__},
                plugin_id=ctx["plugin_id"],
                plugin_version=ctx["plugin_version"],
            )
        self._wait_numeric_handle(handle, timeout=timeout)
        return handle.receipt

    def submit_numeric_task(
        self,
        plugin_id: str,
        action_id: str,
        inputs,
        params: Optional[Mapping[str, Any]] = None,
        *,
        work=None,
        title: str = "",
        timeout: Optional[float] = None,
        trial: bool = False,
        owner: Optional[str] = None,
        request_id: str = "",
    ):
        """按已声明动作提交数值任务；供插件宿主句柄与分派共用。"""
        keep_user_view = preserve_current_view_requested()
        plugin_id = str(plugin_id or "")
        token = self._current_token(plugin_id) if owner is None else str(owner or "")
        if not token or not self._token_is_live(plugin_id, token):
            raise PluginActionError(
                ERROR_STALE_INSTANCE,
                "插件实例已失效，不能提交数值任务。",
                plugin_id=plugin_id,
                reason="stale_instance",
            )
        action_text = str(action_id or "")
        if action_text.startswith("plugin:"):
            parsed_plugin, parsed_action = parse_action_id(action_text)
            if parsed_plugin != plugin_id:
                raise PluginActionError(
                    ERROR_UNKNOWN_ACTION,
                    f"动作标识属于插件 {parsed_plugin!r}，与当前插件 {plugin_id!r} 不一致。",
                    plugin_id=plugin_id,
                    action_id=action_text,
                )
            full_id = action_text
        else:
            try:
                full_id = format_action_id(plugin_id, action_text)
            except PluginActionError as exc:
                raise PluginActionError(
                    ERROR_INVALID_ACTION_ID, exc.message, plugin_id=plugin_id, action_id=action_text
                ) from exc
        ctx = self._resolve_numeric_action(full_id)
        if ctx["instance_token"] != token:
            raise PluginActionError(
                ERROR_STALE_INSTANCE,
                "插件实例已失效，不能提交数值任务。",
                plugin_id=plugin_id,
                action_id=full_id,
                reason="stale_instance",
            )
        declaration = ctx["declaration"]
        resolved_params = validate_action_parameters(declaration, params)
        if isinstance(inputs, NumericInput):
            input_items = (inputs,)
        elif isinstance(inputs, (list, tuple)):
            input_items = tuple(inputs)
        else:
            raise PluginActionError(
                ERROR_WRONG_INPUT_KIND,
                "数值任务 inputs 必须是一个 NumericInput 或它们的序列。",
                action_id=full_id,
            )
        if len(input_items) != len(declaration.inputs):
            raise PluginActionError(
                ERROR_WRONG_INPUT_KIND,
                f"动作 {full_id} 需要 {len(declaration.inputs)} 个输入，收到 {len(input_items)} 个。",
                expected_kinds=list(declaration.inputs),
                input_count=len(input_items),
            )
        for index, (item, expected_kind) in enumerate(zip(input_items, declaration.inputs)):
            if not isinstance(item, NumericInput):
                raise PluginActionError(
                    ERROR_WRONG_INPUT_KIND,
                    f"第 {index + 1} 个输入必须是 NumericInput。",
                    index=index,
                )
            if item.kind != expected_kind:
                raise PluginActionError(
                    ERROR_WRONG_INPUT_KIND,
                    f"动作 {full_id} 第 {index + 1} 个输入需要 {expected_kind}，收到 {item.kind}。",
                    input_kind=item.kind,
                    expected_kind=expected_kind,
                    index=index,
                )
            input_items = input_items[:index] + (self._freeze_numeric_input(item),) + input_items[index + 1:]
        return self._start_numeric_action(
            ctx,
            input_items,
            resolved_params,
            title=title,
            timeout=timeout,
            trial=bool(trial),
            request_id=str(request_id or ""),
            work=work,
            keep_user_view=keep_user_view,
        )

    def cancel_numeric_task(self, plugin_id: str, handle, *, owner: Optional[str] = None) -> bool:
        if not isinstance(handle, NumericTaskHandle):
            return False
        if str(handle.plugin_id) != str(plugin_id or ""):
            return False
        if owner is not None and not self._token_is_live(str(plugin_id or ""), str(owner or "")):
            return False
        return bool(self._numeric_runner.cancel(handle))

    def numeric_task_status(self, handle) -> Dict[str, Any]:
        if not isinstance(handle, NumericTaskHandle):
            raise PluginActionError(ERROR_INVALID_PARAMS, "numeric_task_status 需要 NumericTaskHandle。")
        receipt = handle.receipt
        return {
            "task_id": handle.task_id,
            "action_id": handle.action_id,
            "plugin_id": handle.plugin_id,
            "plugin_version": handle.plugin_version,
            "status": handle.status,
            "done": handle.done(),
            "cancelled": handle.cancelled,
            "progress": handle.progress,
            "message": handle.progress_message,
            "code": str(receipt.get("code") or ""),
            "error": str(receipt.get("message") or ""),
        }

    def _discard_numeric_context(self, handle) -> None:
        task_id = str(getattr(handle, "task_id", "") or "")
        if not task_id:
            return
        self._numeric_contexts.pop(task_id, None)
        self._numeric_owners.pop(task_id, None)

    def _freeze_numeric_input(self, item: NumericInput) -> NumericInput:
        lazy = bool(getattr(item, "lazy", False)) and not bool(getattr(item, "materialized", False))
        data = None
        if lazy:
            shape = tuple(int(value) for value in item.shape)
            dtype = np.dtype(item.dtype)
            nbytes = int(item.nbytes)
            if dtype == object or not np.issubdtype(dtype, np.number):
                raise PluginActionError(
                    ERROR_WRONG_INPUT_KIND, "数值输入 data 必须是数值数组。", input_kind=item.kind
                )
        else:
            try:
                data = np.asarray(item.data)
            except Exception as exc:
                raise PluginActionError(
                    ERROR_WRONG_INPUT_KIND, f"数值输入 data 不是数组：{exc}", input_kind=item.kind
                ) from exc
            if data.dtype == object or not np.issubdtype(data.dtype, np.number):
                raise PluginActionError(
                    ERROR_WRONG_INPUT_KIND, "数值输入 data 必须是数值数组。", input_kind=item.kind
                )
            shape = tuple(int(value) for value in data.shape)
            nbytes = int(data.nbytes)
        ndim = len(shape)
        if item.kind == ACTION_KIND_CURVE:
            if ndim != 1 or len(item.axes) != 1:
                raise PluginActionError(
                    ERROR_WRONG_INPUT_KIND, "curve 输入必须是一维数组并带一条 x 轴。", input_kind=item.kind, shape=list(shape)
                )
        elif item.kind == ACTION_KIND_CURVES:
            if ndim != 2 or len(item.axes) != 1 or len(item.series_labels) != shape[0]:
                raise PluginActionError(
                    ERROR_WRONG_INPUT_KIND, "curves 输入必须是 [曲线数, 点数] 并带一条 x 轴与等量标签。", input_kind=item.kind, shape=list(shape)
                )
        elif item.kind == ACTION_KIND_MAP2D:
            if ndim != 2 or len(item.axes) != 2:
                raise PluginActionError(
                    ERROR_WRONG_INPUT_KIND, "map2d 输入必须是二维数组并带 x/y 两条轴。", input_kind=item.kind, shape=list(shape)
                )
            if shape != (int(np.asarray(item.axes[0].values).size), int(np.asarray(item.axes[1].values).size)):
                raise PluginActionError(
                    ERROR_WRONG_INPUT_KIND, "map2d 输入形状与 x/y 轴长度不一致。", input_kind=item.kind, shape=list(shape)
                )
        elif item.kind in VOLUME_ACTION_KINDS:
            expected = list(VOLUME_ROLES_3D if item.kind == ACTION_KIND_VOLUME3D else VOLUME_ROLES_4D)
            roles = [str(axis.role) for axis in item.axes]
            expected_shape = tuple(int(np.asarray(axis.values).size) for axis in item.axes)
            if roles != expected or ndim != len(expected) or shape != expected_shape:
                raise PluginActionError(
                    ERROR_WRONG_INPUT_KIND, "体数据输入的角色、维度或形状不一致。", input_kind=item.kind, roles=roles, shape=list(shape)
                )
        else:
            raise PluginActionError(ERROR_WRONG_INPUT_KIND, f"未知的输入类型 {item.kind!r}。", input_kind=item.kind)
        if nbytes > MAX_NUMERIC_INPUT_BYTES:
            raise PluginActionError(
                ERROR_RESOURCE_LIMIT,
                f"数值输入占用 {nbytes} 字节，超过上限 {MAX_NUMERIC_INPUT_BYTES}。",
                bytes=int(nbytes),
                limit=MAX_NUMERIC_INPUT_BYTES,
            )
        if not lazy and data.flags.writeable:
            data = np.array(data, copy=True)
            data.setflags(write=False)
        axes = []
        for axis in item.axes:
            values = np.asarray(axis.values)
            if values.flags.writeable:
                values = np.array(values, copy=True)
                values.setflags(write=False)
            axes.append(
                NumericAxis(
                    role=str(axis.role),
                    values=values,
                    label=str(axis.label or ""),
                    unit=str(axis.unit or ""),
                    source=str(axis.source or SOURCE_FILE),
                )
            )
        if lazy:
            return item._frozen_with(axes=tuple(axes))
        return item._frozen_with(data=data, axes=tuple(axes))

    def _start_numeric_action(
        self, ctx, inputs, resolved_params, *, title="", timeout=None,
        trial=False, request_id="", work=None, keep_user_view=False,
    ) -> NumericTaskHandle:
        plugin_id = ctx["plugin_id"]
        token = ctx["instance_token"]
        declaration = ctx["declaration"]
        full_id = ctx["action_id"]
        local_id = ctx["local_action_id"]
        if not self._token_is_live(plugin_id, token):
            raise PluginActionError(
                ERROR_STALE_INSTANCE,
                "插件实例已失效，不能启动数值任务。",
                plugin_id=plugin_id,
                action_id=full_id,
                reason="stale_instance",
            )
        if timeout is None:
            seconds = float(DEFAULT_NUMERIC_TASK_TIMEOUT)
        else:
            try:
                seconds = float(timeout)
            except (TypeError, ValueError) as exc:
                raise PluginActionError(
                    ERROR_INVALID_PARAMS, "timeout 必须是有限正数（秒）。", param="timeout"
                ) from exc
            if not np.isfinite(seconds) or seconds <= 0:
                raise PluginActionError(
                    ERROR_INVALID_PARAMS, "timeout 必须是有限正数（秒）。", param="timeout"
                )
        reason = self._numeric_runner.busy_reason(plugin_id)
        if reason:
            raise PluginActionError(ERROR_TASK_BUSY, reason, plugin_id=plugin_id, action_id=full_id)
        input_items = self._normalize_numeric_inputs(declaration, inputs, full_id)
        first = input_items[0]
        per_input = []
        for item in input_items:
            ranges_binding = None
            if item.ranges:
                ranges_binding = {
                    str(role): [int(pair[0]), int(pair[1])]
                    for role, pair in sorted(item.ranges.items(), key=lambda entry: str(entry[0]))
                }
            frames_binding = None
            reference_binding = None
            if item.kind == ACTION_KIND_VOLUME4D:
                frames_binding = [int(frame) for frame in item.frames]
                reference_binding = [int(frame) for frame in item.reference_frames]
            per_input.append({
                "input_kind": item.kind,
                "source_id": str(item.source_id or ""),
                "page_id": str(item.page_id or ""),
                "source_title": str(item.source_title or ""),
                "page_title": str(item.page_title or ""),
                "snapshot_id": str(item.snapshot_id or ""),
                "data_generation": int(item.data_generation or 0),
                "scope_id": str(item.scope_id or "full"),
                "ranges": ranges_binding,
                "frames": frames_binding,
                "reference_frames": reference_binding,
                "shape": [int(value) for value in item.shape],
            })
        binding = {
            "source_id": per_input[0]["source_id"],
            "page_id": per_input[0]["page_id"],
            "source_title": per_input[0]["source_title"],
            "page_title": per_input[0]["page_title"],
            "snapshot_id": per_input[0]["snapshot_id"],
            "data_generation": per_input[0]["data_generation"],
            "input_kind": per_input[0]["input_kind"],
            "ranges": copy.deepcopy(per_input[0]["ranges"]),
            "frames": copy.deepcopy(per_input[0]["frames"]),
            "reference_frames": copy.deepcopy(per_input[0]["reference_frames"]),
            "inputs": copy.deepcopy(per_input),
            "plugin_id": plugin_id,
            "plugin_version": ctx["plugin_version"],
            "action_id": full_id,
            "instance_token": token,
        }
        digest = action_parameters_digest(resolved_params)
        provenance = {
            "method": "plugin_action",
            "plugin_id": plugin_id,
            "plugin_version": ctx["plugin_version"],
            "action_id": full_id,
            "plugin_action_id": local_id,
            "parameters": copy.deepcopy(resolved_params),
            "parameters_digest": digest,
            "source_id": binding["source_id"],
            "page_id": binding["page_id"],
            "source_title": binding["source_title"],
            "page_title": binding["page_title"],
            "input_kind": binding["input_kind"],
            "data_generation": binding["data_generation"],
            "snapshot_id": binding["snapshot_id"],
            "ranges": copy.deepcopy(binding["ranges"]),
            "frames": copy.deepcopy(binding["frames"]),
            "reference_frames": copy.deepcopy(binding["reference_frames"]),
            "instance_token": token,
            "request_id": str(request_id or ""),
            "trial": bool(trial),
        }
        task_id = uuid.uuid4().hex
        provenance["task_id"] = task_id
        source_label = first.page_title or first.source_title or first.source_id or ""
        default_title = (
            f"{source_label} · {declaration.title or local_id}"
            if source_label
            else str(declaration.title or local_id)
        )
        task_title = str(title or "") or default_title
        base_receipt = {
            "ok": False,
            "status": "queued",
            "code": "",
            "message": "",
            "request_id": str(request_id or ""),
            "action_id": full_id,
            "plugin_id": plugin_id,
            "plugin_action_id": local_id,
            "plugin_version": ctx["plugin_version"],
            "task_id": task_id,
            "trial": bool(trial),
            "binding": copy.deepcopy(binding),
            "validation": None,
            "provenance": None,
            "result": None,
            "details": {},
        }
        handle = NumericTaskHandle(
            task_id=task_id,
            plugin_id=plugin_id,
            action_id=full_id,
            plugin_version=ctx["plugin_version"],
            binding=binding,
            title=task_title,
            timeout=seconds,
            base_receipt=base_receipt,
        )
        instance = ctx["instance"]
        if work is None:
            entry = getattr(instance, "compute_numeric_action", None)
            if not callable(entry):
                raise PluginActionError(
                    ERROR_UNDECLARED_CAPABILITY,
                    f"插件 {plugin_id!r} 未提供 compute_numeric_action 计算入口。",
                    plugin_id=plugin_id,
                    action_id=full_id,
                )

            def runner_work(cancel, progress, _entry=entry, _local=local_id, _inputs=input_items):
                return _entry(_local, _inputs, copy.deepcopy(resolved_params), cancel, progress)
        else:
            if not callable(work):
                raise PluginActionError(
                    ERROR_UNDECLARED_CAPABILITY,
                    "数值任务的计算入口必须可调用。",
                    plugin_id=plugin_id,
                    action_id=full_id,
                )

            def runner_work(cancel, progress, _entry=work, _inputs=input_items):
                return _entry(_inputs, copy.deepcopy(resolved_params), cancel, progress)
        output_kind = declaration.output

        def validate_output(raw):
            return validate_and_describe_numeric_output(raw, output_kind)

        context = {
            "handle": handle,
            "plugin_id": plugin_id,
            "instance": instance,
            "instance_token": token,
            "declaration": declaration,
            "action_id": full_id,
            "local_action_id": local_id,
            "plugin_version": ctx["plugin_version"],
            "params": copy.deepcopy(resolved_params),
            "parameters_digest": digest,
            "inputs": input_items,
            "title": task_title,
            "trial": bool(trial),
            "request_id": str(request_id or ""),
            "binding": copy.deepcopy(binding),
            "provenance": provenance,
            "keep_user_view": bool(keep_user_view),
        }
        self._numeric_contexts[task_id] = context
        self._numeric_owners[task_id] = token
        submitted = self._numeric_runner.submit(
            handle, runner_work, validate=validate_output, timeout=seconds, owner=token
        )
        if submitted is None:
            self._numeric_contexts.pop(task_id, None)
            self._numeric_owners.pop(task_id, None)
            reason = self._numeric_runner.busy_reason(plugin_id) or "数值任务未能进入队列。"
            raise PluginActionError(ERROR_TASK_BUSY, reason, plugin_id=plugin_id, action_id=full_id)
        return handle

    def _normalize_numeric_inputs(self, declaration, inputs, full_id):
        if isinstance(inputs, NumericInput):
            items = (inputs,)
        elif isinstance(inputs, (list, tuple)):
            items = tuple(inputs)
        else:
            raise PluginActionError(
                ERROR_WRONG_INPUT_KIND,
                "数值任务 inputs 必须是一个 NumericInput 或它们的序列。",
                action_id=full_id,
            )
        if len(items) != len(declaration.inputs):
            raise PluginActionError(
                ERROR_WRONG_INPUT_KIND,
                f"动作 {full_id} 需要 {len(declaration.inputs)} 个输入，收到 {len(items)} 个。",
                expected_kinds=list(declaration.inputs),
                input_count=len(items),
            )
        normalized = []
        for index, (item, expected_kind) in enumerate(zip(items, declaration.inputs)):
            if not isinstance(item, NumericInput):
                raise PluginActionError(
                    ERROR_WRONG_INPUT_KIND, f"第 {index + 1} 个输入必须是 NumericInput。", index=index
                )
            if item.kind != expected_kind:
                raise PluginActionError(
                    ERROR_WRONG_INPUT_KIND,
                    f"动作 {full_id} 第 {index + 1} 个输入需要 {expected_kind}，收到 {item.kind}。",
                    input_kind=item.kind,
                    expected_kind=expected_kind,
                    index=index,
                )
            normalized.append(self._freeze_numeric_input(item))
        return tuple(normalized)

    def on_numeric_succeeded(self, handle, validated, summary) -> None:
        task_id = str(getattr(handle, "task_id", "") or "")
        ctx = self._numeric_contexts.get(task_id)
        if ctx is None:
            return
        if handle.done():
            self._discard_numeric_context(handle)
            return
        if self._closing:
            self._discard_numeric_context(handle)
            handle._fail(ERROR_CANCELLED, "会话已关闭，结果已丢弃。", status="cancelled")
            return
        if handle.cancelled:
            self._discard_numeric_context(handle)
            handle._fail(ERROR_CANCELLED, "数值任务已取消。", status="cancelled")
            return
        if not self._token_is_live(ctx["plugin_id"], ctx["instance_token"]):
            self._discard_numeric_context(handle)
            handle._fail(
                ERROR_STALE_INSTANCE,
                "插件实例已失效，结果已丢弃。",
                status="failed",
                details={"reason": "stale_instance"},
            )
            return
        try:
            result_ref = self._apply_numeric_side_effect(ctx, handle, validated, summary)
        except PluginActionError as exc:
            self._discard_numeric_context(handle)
            handle._fail(exc.code, exc.message, status="failed", details=exc.details)
            return
        except Exception as exc:
            self._discard_numeric_context(handle)
            handle._fail(
                ERROR_RESULT_REGISTER_FAILED,
                f"结果登记失败：{type(exc).__name__}: {exc}",
                status="failed",
                details={"type": type(exc).__name__},
            )
            return
        provenance = copy.deepcopy(ctx["provenance"])
        provenance["title"] = str(ctx["title"])
        receipt = {
            "ok": True,
            "status": "succeeded",
            "code": "",
            "message": "",
            "request_id": ctx["request_id"],
            "action_id": ctx["action_id"],
            "plugin_id": ctx["plugin_id"],
            "plugin_action_id": ctx["local_action_id"],
            "plugin_version": ctx["plugin_version"],
            "task_id": handle.task_id,
            "trial": bool(ctx["trial"]),
            "binding": copy.deepcopy(ctx["binding"]),
            "validation": copy.deepcopy(summary),
            "provenance": provenance,
            "result": copy.deepcopy(result_ref),
            "details": {},
        }
        self._discard_numeric_context(handle)
        handle._succeed(receipt, validated)

    def _apply_numeric_side_effect(self, ctx, handle, validated, summary):
        declaration = ctx["declaration"]
        kind = declaration.output
        trial = bool(ctx["trial"])
        side_effect = declaration.side_effect
        label = str(summary.get("label") or "")
        unit = str(summary.get("unit") or "")
        base_title = str(ctx["title"] or "")
        result_ref = {
            "kind": kind,
            "trial": trial,
            "registered": False,
            "page_id": "",
            "source_id": "",
            "path": "",
            "reopened": None,
            "title": base_title,
            "label": label,
            "unit": unit,
            "shape": list(summary.get("shape") or []),
            "side_effect": side_effect,
        }
        if trial or side_effect == SIDE_EFFECT_READ_ONLY:
            return result_ref
        if side_effect == SIDE_EFFECT_CREATES_PAGE:
            page_ref = self._register_numeric_page(ctx, validated, summary)
            result_ref.update({
                "registered": True,
                "page_id": page_ref["page_id"],
                "title": page_ref["title"],
                "page_kind": page_ref.get("page_kind", ""),
                "source_page_id": page_ref.get("source_page_id", ""),
                "source_title": page_ref.get("source_title", ""),
            })
            return result_ref
        if side_effect == SIDE_EFFECT_WRITES_FILE:
            opened = self._save_numeric_volume(ctx, validated, summary)
            result_ref.update({
                "registered": True,
                "source_id": str(opened.get("source_id", "") or ""),
                "page_id": str(opened.get("page_id", "") or ""),
                "path": str(opened.get("path", "") or ""),
                "reopened": copy.deepcopy(opened.get("reopened")),
                "title": str(opened.get("title") or base_title),
                "owning_source_id": str(ctx["binding"].get("source_id") or ""),
            })
            return result_ref
        raise PluginActionError(ERROR_INVALID_DECLARATION, f"未知的副作用 {side_effect!r}。")

    def _numeric_analysis_meta(self, ctx, input_item, summary, title, provenance):
        binding = ctx["binding"]
        source_page_id = str(binding.get("page_id") or input_item.page_id or "")
        source_title = str(input_item.page_title or input_item.source_title or "")
        return {
            "plugin_id": ctx["plugin_id"],
            "plugin_version": ctx["plugin_version"],
            "action_id": ctx["action_id"],
            "plugin_action_id": ctx["local_action_id"],
            "method": "plugin_action",
            "task_id": str(ctx["handle"].task_id),
            "snapshot_id": str(binding.get("snapshot_id") or input_item.snapshot_id or ""),
            "data_generation": int(input_item.data_generation or 0),
            "source_page_id": source_page_id,
            "source_id": str(binding.get("source_id") or input_item.source_id or ""),
            "source_title": source_title,
            "source_description": input_item.describe(),
            "scope_id": str(input_item.scope_id or "full"),
            "params": copy.deepcopy(ctx["params"]),
            "submitted_params": copy.deepcopy(ctx["params"]),
            "parameters_digest": ctx["parameters_digest"],
            "source_recipe_id": (
                input_item.source.get("recipe_id") if isinstance(input_item.source, Mapping) else None
            ),
            "request_id": str(ctx["request_id"] or ""),
            "binding": copy.deepcopy(binding),
            "provenance": copy.deepcopy(provenance),
            "trial": False,
        }

    def _register_numeric_page(self, ctx, validated, summary):
        kind = ctx["declaration"].output
        input_item = ctx["inputs"][0]
        source_page_id = str(ctx["binding"].get("page_id") or input_item.page_id or "")
        if not source_page_id:
            raise PluginActionError(
                ERROR_RESULT_REGISTER_FAILED, "缺少来源页面，无法登记结果页。", kind=kind
            )
        source_title = str(input_item.page_title or input_item.source_title or "")
        title = (
            str(getattr(validated, "title", "") or "")
            or str(ctx["title"] or "")
            or f"{source_title or '插件'} · {ctx['local_action_id']}"
        )
        scope_id = str(input_item.scope_id or "full")
        provenance = copy.deepcopy(ctx["provenance"])
        provenance["title"] = title
        analysis_meta = self._numeric_analysis_meta(ctx, input_item, summary, title, provenance)
        window = self.window
        if kind == ACTION_KIND_CURVE:
            params = {
                "curve_kind": "plugin_curve",
                ANALYSIS_PARAMS_KEY: analysis_meta,
                "base_curve": {
                    "recipe_id": analysis_meta.get("source_recipe_id"),
                    "curve_kind": "plugin_curve",
                    "title": title,
                    "source_title": source_title,
                    "label": title,
                    "xlabel": validated.x_axis_label(),
                    "x_data": [float(value) for value in np.asarray(validated.x, dtype=float).reshape(-1)],
                    "y_data": [float(value) for value in np.asarray(validated.y, dtype=float).reshape(-1)],
                },
            }
            method = getattr(window, "add_plugin_result_page", None)
        elif kind == ACTION_KIND_CURVES:
            x_data = [float(value) for value in np.asarray(validated.x, dtype=float).reshape(-1)]
            series = [
                {
                    "label": str(item.label),
                    "x_data": x_data,
                    "y_data": [float(value) for value in np.asarray(item.y, dtype=float).reshape(-1)],
                }
                for item in validated.series
            ]
            params = {
                "plugin_analysis": analysis_meta,
                "curves": {
                    "xlabel": validated.x_axis_label(),
                    "ylabel": validated.y_axis_label(),
                    "series": series,
                },
            }
            method = getattr(window, "add_plugin_curves_page", None)
        elif kind == ACTION_KIND_MAP2D:
            params = {
                "plugin_analysis": analysis_meta,
                "map": {
                    "x": [float(value) for value in np.asarray(validated.x, dtype=float).reshape(-1)],
                    "y": [float(value) for value in np.asarray(validated.y, dtype=float).reshape(-1)],
                    "data": np.asarray(validated.data, dtype=float).tolist(),
                    "xlabel": validated.x_axis_label(),
                    "ylabel": validated.y_axis_label(),
                    "value_label": str(validated.value_label),
                    "value_unit": str(validated.value_unit),
                    "x_unit": str(validated.x_unit),
                    "y_unit": str(validated.y_unit),
                },
            }
            method = getattr(window, "add_plugin_map_page", None)
        else:
            raise PluginActionError(
                ERROR_INVALID_DECLARATION,
                f"creates_page 副作用不支持输出类型 {kind}。",
                kind=kind,
            )
        if not callable(method):
            raise PluginActionError(
                ERROR_RESULT_REGISTER_FAILED, f"宿主缺少登记 {kind} 结果页的入口。", kind=kind
            )
        try:
            created = method(
                title=title,
                source_page_id=source_page_id,
                source_title=source_title,
                data_scope_id=scope_id,
                params=params,
            )
        except Exception as exc:
            raise PluginActionError(
                ERROR_RESULT_REGISTER_FAILED,
                f"结果页登记失败：{type(exc).__name__}: {exc}",
                kind=kind,
                type=type(exc).__name__,
            ) from exc
        if created is None:
            raise PluginActionError(ERROR_RESULT_REGISTER_FAILED, "宿主未创建结果页。", kind=kind)
        page_id = created if isinstance(created, str) else str(getattr(created, "page_id", "") or "")
        if not page_id:
            raise PluginActionError(ERROR_RESULT_REGISTER_FAILED, "结果页缺少 page_id。", kind=kind)
        actual_title = str(getattr(created, "title", title) or title)
        page_kind = str(getattr(created, "page_kind", "") or "")
        return {
            "page_id": page_id,
            "title": actual_title,
            "page_kind": page_kind,
            "source_page_id": source_page_id,
            "source_title": source_title,
        }

    def _numeric_results_dir(self):
        window = self.window
        raw = None
        namespace = getattr(window, "__dict__", None)
        if isinstance(namespace, dict):
            raw = namespace.get("plugin_results_dir")
        if raw is None:
            try:
                raw = getattr(window, "plugin_results_dir", None)
            except Exception:
                raw = None
        if callable(raw):
            try:
                raw = raw()
            except Exception:
                raw = None
        if not raw:
            settings = getattr(window, "settings", None)
            if settings is not None and hasattr(settings, "value"):
                try:
                    raw = settings.value("plugins/results_directory", "")
                except Exception:
                    raw = ""
        if not raw:
            base = os.environ.get("LOCALAPPDATA") or os.environ.get("APPDATA") or str(Path.home())
            raw = os.path.join(base, "BandScope", "plugin-results")
        folder = Path(str(raw))
        folder.mkdir(parents=True, exist_ok=True)
        return folder

    def _save_numeric_volume(self, ctx, validated, summary):
        declaration = ctx["declaration"]
        kind = declaration.output
        binding = ctx["binding"]
        source_id = str(binding.get("source_id") or "")
        if not source_id:
            raise PluginActionError(
                ERROR_RESULT_REGISTER_FAILED,
                "体数据结果缺少来源数据源标识，无法登记原源。",
                kind=kind,
            )
        try:
            from bandscope.app.volume_results import save_and_open
            from bandscope.agent.tools import Rejected
        except Exception as exc:
            raise PluginActionError(
                ERROR_RESULT_REGISTER_FAILED, f"体数据结果登记入口不可用：{exc}", kind=kind
            ) from exc
        volume_kind = "volume_4d" if kind == ACTION_KIND_VOLUME4D else "volume_3d"
        title = (
            str(getattr(validated, "title", "") or "")
            or str(ctx["title"] or "")
            or f"{ctx['plugin_id']} {ctx['local_action_id']}"
        )
        axes = []
        for axis in validated.axes:
            axes.append({
                "role": str(axis.role),
                "values": np.asarray(axis.values, dtype=np.float64).reshape(-1),
                "unit": str(axis.unit or ""),
                "label": str(axis.label or ""),
            })
        result = {
            "name": str(validated.name or title),
            "kind": volume_kind,
            "label": str(validated.label or summary.get("label") or ""),
            "unit": str(validated.unit or summary.get("unit") or ""),
            "axes": axes,
            "data": validated.data,
        }
        scan_points = []
        for axis in validated.axes:
            if str(axis.role) == "T":
                scan_points = [
                    float(value) for value in np.asarray(axis.values, dtype=np.float64).reshape(-1)
                ]
        analysis_params = {
            "action_id": ctx["action_id"],
            "plugin_action_id": ctx["local_action_id"],
            "method": "plugin_action",
            "parameters": copy.deepcopy(ctx["params"]),
            "parameters_digest": ctx["parameters_digest"],
            "request_id": str(ctx["request_id"] or ""),
        }
        analysis = {
            "plugin_id": ctx["plugin_id"],
            "plugin_version": ctx["plugin_version"],
            "source_id": source_id,
            "title": title,
            "params": analysis_params,
            "scan_points": scan_points,
        }
        try:
            folder = self._numeric_results_dir()
        except Exception as exc:
            raise PluginActionError(
                ERROR_RESULT_REGISTER_FAILED,
                f"无法准备结果目录：{type(exc).__name__}: {exc}",
                kind=kind,
            ) from exc
        filename = f"{ctx['plugin_id']}-{ctx['local_action_id']}-{ctx['handle'].task_id}.npz"
        try:
            opened = save_and_open(
                self.window,
                result,
                directory=str(folder),
                filename=filename,
                analysis=analysis,
                activate=not bool(ctx.get("keep_user_view", False)),
            )
        except Rejected as exc:
            code = getattr(exc, "code", "result_register_failed") or "result_register_failed"
            raise PluginActionError(
                ERROR_RESULT_REGISTER_FAILED,
                f"体数据结果另存或打开失败：{code}",
                kind=kind,
                reason=code,
                rejected=copy.deepcopy(getattr(exc, "details", {})),
            ) from exc
        except PluginActionError:
            raise
        except Exception as exc:
            raise PluginActionError(
                ERROR_RESULT_REGISTER_FAILED,
                f"体数据结果另存或打开失败：{type(exc).__name__}: {exc}",
                kind=kind,
                type=type(exc).__name__,
            ) from exc
        opened = dict(opened or {})
        opened.setdefault("title", title)
        return opened

    def _wait_numeric_handle(self, handle, timeout=None) -> None:
        wait_seconds = float(timeout if timeout is not None else DEFAULT_NUMERIC_TASK_TIMEOUT)
        deadline = time.monotonic() + max(0.1, wait_seconds) + 5.0
        app = QCoreApplication.instance()
        pump = app is not None and threading.current_thread() is threading.main_thread()
        if pump:
            while not handle.done() and time.monotonic() < deadline:
                app.processEvents()
                if handle.done():
                    break
                time.sleep(0.002)
            app.processEvents()
        else:
            handle.wait(timeout=max(0.0, deadline - time.monotonic()))
        if not handle.done():
            handle._fail(
                ERROR_TIMEOUT,
                f"数值任务超时（超过 {wait_seconds:g} 秒）。",
                status="timeout",
                details={"timeout": wait_seconds},
            )
            try:
                self._numeric_runner.cancel(handle)
            except Exception:
                pass

    @staticmethod
    def _axis_slice_error_receipt(
        plugin_id, code, message, *, status="rejected", plugin_version="", trial=False,
        show=True, planes=(), source_page_id="", source_title="", details=None,
    ):
        plane_names = [str(item) for item in (planes or ())]
        code_text = str(code or "invalid_request")
        message_text = str(message or code or "失败")
        return {
            "ok": False,
            "status": str(status or "rejected"),
            "code": code_text,
            "message": message_text,
            "plugin_id": str(plugin_id or ""),
            "plugin_version": str(plugin_version or ""),
            "trial": bool(trial),
            "show": bool(show),
            "source_page_id": str(source_page_id or ""),
            "source_title": str(source_title or ""),
            "registered": 0,
            "slices": [
                {
                    "plane": plane,
                    "page_id": "",
                    "title": "",
                    "view_opened": False,
                    "view_id": "",
                    "registered": False,
                    "code": code_text,
                    "message": message_text,
                }
                for plane in plane_names
            ],
            "completed_planes": [],
            "failed_planes": [
                {"plane": plane, "code": code_text, "message": message_text}
                for plane in plane_names
            ],
            "details": copy.deepcopy(dict(details or {})),
        }

    def create_axis_slices(
        self,
        plugin_id: str,
        page_id=None,
        *,
        planes=AXIS_SLICE_PLANES,
        show: bool = True,
        trial: bool = False,
        owner: Optional[str] = None,
    ):
        """API 7：从同一张三维图一次生成 XY / XZ / YZ 切片页，返回 JSON 安全回执。"""
        plugin_id = str(plugin_id or "")
        record = self.manager.record(plugin_id)
        manifest = getattr(record, "manifest", None) if record is not None else None
        if manifest is None and record is not None:
            manifest = getattr(getattr(record, "instance", None), "manifest", None)
        try:
            api_version = int(getattr(manifest, "api_version", 0) or 0)
        except (TypeError, ValueError):
            api_version = 0
        plugin_version = self._plugin_version(plugin_id)
        is_trial = bool(trial) or (
            record is not None and getattr(record, "origin", "") == "sandbox"
        ) or self.plugin_in_trial(plugin_id)
        if owner is not None:
            if not owner or not self._token_is_live(plugin_id, str(owner)):
                return self._axis_slice_error_receipt(
                    plugin_id, ERROR_STALE_INSTANCE, "插件实例已失效，请使用当前实例。",
                    plugin_version=plugin_version, trial=is_trial, show=show,
                    details={"reason": "stale_instance"},
                )
        if record is None or not self.record_is_open(record):
            kind, detail = self.plugin_lifecycle(plugin_id)
            message = detail or str(
                getattr(record, "load_error", "") or f"插件 {plugin_id!r} 当前没有加载。"
            )
            return self._axis_slice_error_receipt(
                plugin_id, ERROR_PLUGIN_NOT_LOADED, message,
                plugin_version=plugin_version, trial=is_trial, show=show,
                details={"state": kind},
            )
        capabilities = set(getattr(manifest, "capabilities", ()) or ())
        if api_version < 7 or CAPABILITY_HOST_AXIS_SLICES not in capabilities:
            if api_version < 7:
                message = (
                    f"插件 {plugin_id!r} 的接口版本为 {api_version}；"
                    "创建轴向切片需要接口版本 7 并声明 host_axis_slices 能力。"
                )
            else:
                message = (
                    f"插件 {plugin_id!r} 未声明 host_axis_slices 能力，"
                    "不能请求宿主创建轴向切片。"
                )
            return self._axis_slice_error_receipt(
                plugin_id, ERROR_UNDECLARED_CAPABILITY, message,
                plugin_version=plugin_version, trial=is_trial, show=show,
                details={"api_version": api_version, "capability": CAPABILITY_HOST_AXIS_SLICES},
            )
        try:
            from bandscope.app import axis_slice_operations
        except Exception as exc:
            return self._axis_slice_error_receipt(
                plugin_id, ERROR_SLICE_FAILED,
                f"轴向切片模块不可用：{type(exc).__name__}: {exc}",
                status="failed", plugin_version=plugin_version, trial=is_trial, show=show,
            )
        try:
            plane_names = axis_slice_operations.normalize_planes(planes)
        except ValueError as exc:
            return self._axis_slice_error_receipt(
                plugin_id, ERROR_INVALID_PARAMS, str(exc),
                plugin_version=plugin_version, trial=is_trial, show=show,
            )
        window = self.window
        workspace = getattr(window, "left_workspace", None)
        if workspace is None:
            return self._axis_slice_error_receipt(
                plugin_id, ERROR_INPUT_UNAVAILABLE,
                "主窗口当前没有可用的工作区，无法生成切片。",
                plugin_version=plugin_version, trial=is_trial, show=show, planes=plane_names,
            )
        source = None
        source_missing_message = ""
        requested_page = str(page_id).strip() if page_id is not None else ""
        manager = self._source_manager(window)
        current_spec = None
        getter = getattr(workspace, "current_spec", None)
        if callable(getter):
            try:
                current_spec = getter()
            except Exception:
                current_spec = None
        current_page_id = str(getattr(current_spec, "page_id", "") or "")
        if not current_page_id:
            current_page_id = str(getattr(workspace, "current_page_id", "") or "")

        def _workspace_page(pid):
            finder = getattr(workspace, "page_by_id", None)
            if callable(finder):
                try:
                    found = finder(pid)
                except Exception:
                    found = None
                if found is not None:
                    return found
            specs = getattr(workspace, "page_specs", None)
            if isinstance(specs, Mapping):
                return specs.get(pid)
            return None

        def _source_is_active(owner_id):
            checker = getattr(manager, "is_active", None)
            if not callable(checker):
                return True
            try:
                return bool(checker(owner_id))
            except Exception:
                return True

        def _inactive_source_receipt(owner_id):
            session_obj = None
            lookup = getattr(manager, "get", None)
            if callable(lookup):
                try:
                    session_obj = lookup(owner_id)
                except Exception:
                    session_obj = None
            alias = str(getattr(session_obj, "alias", "") or "")
            if not alias:
                alias_for = getattr(manager, "alias_for", None)
                if callable(alias_for):
                    try:
                        alias = str(alias_for(owner_id) or "")
                    except Exception:
                        alias = ""
            alias = alias or str(owner_id or "")
            return self._axis_slice_error_receipt(
                plugin_id, ERROR_INACTIVE_SOURCE,
                f"这张图属于「{alias}」，它不是当前数据源。请先切回该数据源。",
                plugin_version=plugin_version, trial=is_trial, show=show,
                planes=plane_names,
                details={"owner_id": str(owner_id or ""), "alias": alias},
            )

        if not requested_page:
            source = current_spec
            if source is None and current_page_id:
                source = _workspace_page(current_page_id)
            if source is None:
                source_missing_message = "当前没有可用的三维页面，请先打开一张三维图。"
        else:
            source = _workspace_page(requested_page)
            if source is None:
                # 当前工作区里没有这张图：若它属于非活动数据源，明确告知来源，
                # 不再去后台会话里取页或借用活动窗口的数据。
                owner_id = None
                if manager is not None:
                    try:
                        owner_id = manager.owner_of(requested_page)
                    except Exception:
                        owner_id = None
                if owner_id is not None and not _source_is_active(owner_id):
                    return _inactive_source_receipt(owner_id)
                source_missing_message = (
                    f"找不到页面 {requested_page!r}；页面可能已删除，或来源已关闭。"
                )
            else:
                requested_current_id = str(
                    getattr(source, "page_id", "") or requested_page
                )
                if requested_current_id != current_page_id:
                    return self._axis_slice_error_receipt(
                        plugin_id, ERROR_NOT_CURRENT_PAGE,
                        "这张图不是当前显示的图。请先切到它，再点这个按钮。",
                        plugin_version=plugin_version, trial=is_trial, show=show,
                        planes=plane_names, source_page_id=requested_current_id,
                        source_title=str(getattr(source, "title", "") or ""),
                        details={"current_page_id": current_page_id},
                    )
        if source is None:
            return self._axis_slice_error_receipt(
                plugin_id, ERROR_INPUT_UNAVAILABLE,
                source_missing_message or "找不到可用的三维页面。",
                plugin_version=plugin_version, trial=is_trial, show=show, planes=plane_names,
            )
        source_page_id = str(getattr(source, "page_id", "") or "")
        source_title = str(getattr(source, "title", "") or "")
        page_kind = str(getattr(source, "page_kind", "") or "")
        if manager is not None:
            try:
                owner_id = manager.owner_of(source_page_id)
            except Exception:
                owner_id = None
            if owner_id is None:
                return self._axis_slice_error_receipt(
                    plugin_id, ERROR_INPUT_UNAVAILABLE,
                    "来源已关闭或页面已不属于任何数据源，无法生成切片。",
                    plugin_version=plugin_version, trial=is_trial, show=show, planes=plane_names,
                    source_page_id=source_page_id, source_title=source_title,
                )
            if not _source_is_active(owner_id):
                return _inactive_source_receipt(owner_id)
            is_closing = getattr(manager, "is_closing", None)
            if callable(is_closing):
                try:
                    closing = bool(is_closing(owner_id))
                except Exception:
                    closing = False
                if closing:
                    return self._axis_slice_error_receipt(
                        plugin_id, ERROR_INPUT_UNAVAILABLE, "来源正在关闭，无法生成切片。",
                        plugin_version=plugin_version, trial=is_trial, show=show,
                        planes=plane_names, source_page_id=source_page_id,
                        source_title=source_title,
                    )
            get_session = getattr(manager, "get", None)
            if callable(get_session):
                try:
                    session_obj = get_session(owner_id)
                except Exception:
                    session_obj = None
                if session_obj is None:
                    return self._axis_slice_error_receipt(
                        plugin_id, ERROR_INPUT_UNAVAILABLE, "来源已关闭，无法生成切片。",
                        plugin_version=plugin_version, trial=is_trial, show=show,
                        planes=plane_names, source_page_id=source_page_id,
                        source_title=source_title,
                    )
        if page_kind not in axis_slice_operations.SLICE_SOURCE_KINDS:
            return self._axis_slice_error_receipt(
                plugin_id, ERROR_NOT_3D_PAGE,
                "当前显示的不是三维图，请先切到三维图再点这个按钮。",
                plugin_version=plugin_version, trial=is_trial, show=show, planes=plane_names,
                source_page_id=source_page_id, source_title=source_title,
            )
        persist = getattr(window, "_persist_active_page_state", None)
        if callable(persist):
            try:
                persist()
            except Exception:
                pass
        axis_indices = axis_slice_operations.axis_indices_for_planes(plane_names)
        try:
            batch = axis_slice_operations.build_axis_slice_specs(window, source, axis_indices)
        except Exception as exc:
            return self._axis_slice_error_receipt(
                plugin_id, ERROR_SLICE_FAILED,
                f"切片生成失败：{type(exc).__name__}: {exc}",
                status="failed", plugin_version=plugin_version, trial=is_trial, show=show,
                planes=plane_names, source_page_id=source_page_id, source_title=source_title,
                details={"type": type(exc).__name__},
            )
        if batch.code:
            failure_status = (
                "rejected"
                if batch.code in {ERROR_INPUT_UNAVAILABLE, ERROR_NOT_3D_PAGE, ERROR_CROP_EMPTY, ERROR_INVALID_PARAMS}
                else "failed"
            )
            return self._axis_slice_error_receipt(
                plugin_id, batch.code, batch.message, status=failure_status,
                plugin_version=plugin_version, trial=is_trial, show=show, planes=plane_names,
                source_page_id=source_page_id, source_title=source_title,
            )
        if is_trial:
            slices = []
            for item in batch.items:
                if item.spec is None:
                    slices.append({
                        "plane": item.plane,
                        "page_id": "",
                        "title": f"{axis_slice_operations.AXIS_PLANE_NAMES[item.axis_index]} 切片",
                        "view_opened": False,
                        "view_id": "",
                        "registered": False,
                        "code": item.code or ERROR_SLICE_FAILED,
                        "message": item.message or "切片无法生成。",
                    })
                else:
                    slices.append({
                        "plane": item.plane,
                        "page_id": "",
                        "title": str(getattr(item.spec, "title", "") or ""),
                        "view_opened": False,
                        "view_id": "",
                        "registered": False,
                        "code": "",
                        "message": "试用模式仅计算切片，未登记页面。",
                    })
            completed = [item["plane"] for item in slices if not item["code"]]
            failed = [
                {"plane": item["plane"], "code": item["code"], "message": item["message"]}
                for item in slices if item["code"]
            ]
            ok = not failed
            if ok:
                status = "succeeded"
                code = ""
                message = (
                    f"试用模式：已生成 {'、'.join(p.upper() for p in completed)} 切片，未登记页面。"
                )
            elif completed:
                status = "partial"
                code = failed[0]["code"] or ERROR_SLICE_FAILED
                message = (
                    f"试用模式：已完成 {'、'.join(p.upper() for p in completed)}；未完成："
                    + "；".join(f"{item['plane'].upper()}：{item['message']}" for item in failed)
                    + "。可用 planes 只重试缺少的方向。"
                )
            else:
                status = "failed"
                code = failed[0]["code"] or ERROR_SLICE_FAILED
                message = "试用模式：未能生成任何切片：" + "；".join(
                    f"{item['plane'].upper()}：{item['message']}" for item in failed
                )
            return {
                "ok": bool(ok),
                "status": status,
                "code": code,
                "message": message,
                "plugin_id": plugin_id,
                "plugin_version": plugin_version,
                "trial": True,
                "show": bool(show),
                "source_page_id": source_page_id,
                "source_title": source_title,
                "registered": 0,
                "slices": slices,
                "completed_planes": completed,
                "failed_planes": failed,
                "details": {},
            }
        slices = []
        registered_count = 0
        for item in batch.items:
            spec = item.spec
            if spec is None:
                slices.append({
                    "plane": item.plane,
                    "page_id": "",
                    "title": f"{axis_slice_operations.AXIS_PLANE_NAMES[item.axis_index]} 切片",
                    "view_opened": False,
                    "view_id": "",
                    "registered": False,
                    "code": item.code or ERROR_SLICE_FAILED,
                    "message": item.message or "切片无法生成。",
                })
                continue
            view_id = ""
            view_opened = False
            item_code = ""
            item_message = ""
            registered = False
            try:
                if show:
                    publisher = getattr(workspace, "add_result_page", None)
                    if callable(publisher):
                        outcome = publisher(spec)
                        if isinstance(outcome, str):
                            view_id = outcome
                        elif outcome is None:
                            item_code = ERROR_MAX_VIEWS
                            item_message = "已打开六个视图，关闭一格后可从页面列表拖入。"
                        else:
                            view_id = str(getattr(outcome, "view_id", "") or "")
                        view_opened = bool(view_id)
                        if not view_opened and not item_code:
                            item_code = ERROR_MAX_VIEWS
                            item_message = "已打开六个视图，关闭一格后可从页面列表拖入。"
                        registered = True
                    else:
                        register = getattr(workspace, "add_page_inactive", None) or getattr(
                            workspace, "add_page", None
                        )
                        if callable(register):
                            register(spec)
                            registered = True
                            item_message = "当前工作区不支持打开结果视图，页面已登记到页面列表。"
                        else:
                            item_code = ERROR_RESULT_REGISTER_FAILED
                            item_message = "当前工作区不支持登记结果页。"
                else:
                    register = getattr(window, "_add_page_inactive_to_active_session", None)
                    if callable(register):
                        register(spec)
                        registered = True
                        item_message = "仅登记页面，未打开视图。"
                    else:
                        register = getattr(workspace, "add_page_inactive", None) or getattr(
                            workspace, "add_page", None
                        )
                        if callable(register):
                            register(spec)
                            registered = True
                            item_message = "仅登记页面，未打开视图。"
                        else:
                            item_code = ERROR_RESULT_REGISTER_FAILED
                            item_message = "当前工作区不支持登记结果页。"
            except Exception as exc:
                item_code = ERROR_RESULT_REGISTER_FAILED
                item_message = f"结果页登记失败：{type(exc).__name__}: {exc}"
                registered = False
            if registered:
                registered_count += 1
            slices.append({
                "plane": item.plane,
                "page_id": str(getattr(spec, "page_id", "") or "") if registered else "",
                "title": str(getattr(spec, "title", "") or ""),
                "view_opened": bool(view_opened),
                "view_id": str(view_id or ""),
                "registered": bool(registered),
                "code": item_code,
                "message": item_message,
            })
        completed = [item["plane"] for item in slices if item["registered"]]
        failed = [
            {"plane": item["plane"], "code": item["code"], "message": item["message"]}
            for item in slices if not item["registered"]
        ]
        ok = not failed
        if ok:
            status = "succeeded"
            code = ""
            no_view = [item["plane"] for item in slices if show and not item["view_opened"]]
            if no_view:
                message = (
                    f"已生成 {len(slices)} 张切片并登记到页面列表；"
                    f"{'、'.join(p.upper() for p in no_view)} 未打开视图："
                    "已打开六个视图，关闭一格后可从页面列表拖入。"
                )
            elif show:
                message = f"已生成 {len(slices)} 张切片并为结果打开视图。"
            else:
                message = f"已生成 {len(slices)} 张切片并登记到页面列表（未切换当前页，未打开视图）。"
        elif completed:
            status = "partial"
            code = failed[0]["code"] or ERROR_SLICE_FAILED
            message = (
                f"已完成 {'、'.join(p.upper() for p in completed)}；未完成："
                + "；".join(f"{item['plane'].upper()}：{item['message']}" for item in failed)
                + "。可用 planes 只重试缺少的方向。"
            )
        else:
            status = "failed"
            code = failed[0]["code"] or ERROR_SLICE_FAILED
            message = "未能生成任何切片：" + "；".join(
                f"{item['plane'].upper()}：{item['message']}" for item in failed
            )
        return {
            "ok": bool(ok),
            "status": status,
            "code": code,
            "message": message,
            "plugin_id": plugin_id,
            "plugin_version": plugin_version,
            "trial": False,
            "show": bool(show),
            "source_page_id": source_page_id,
            "source_title": source_title,
            "registered": int(registered_count),
            "slices": slices,
            "completed_planes": completed,
            "failed_planes": failed,
            "details": {},
        }

    def capture_numeric_input(
        self,
        plugin_id: str,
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
        kind_text = str(kind or "")
        if kind_text not in ACTION_KINDS:
            raise PluginActionError(
                ERROR_WRONG_INPUT_KIND,
                f"未知的输入类型 {kind!r}；可用：{'、'.join(ACTION_KINDS)}。",
                input_kind=kind_text,
            )
        if kind_text in VOLUME_ACTION_KINDS:
            return self._capture_volume_input(
                plugin_id, kind_text, source_id, page_id, ranges, frames, reference_frames,
                output_kind=output_kind,
            )
        if ranges not in (None, {}, ()) or frames not in (None, (), []) or reference_frames not in (None, (), []):
            raise PluginActionError(
                ERROR_INVALID_BINDING,
                "只有体数据输入支持 ranges / frames / reference_frames。",
                input_kind=kind_text,
            )
        spec = self._resolve_numeric_page_spec(page_id)
        if spec is None:
            raise PluginActionError(
                ERROR_INPUT_UNAVAILABLE,
                f"找不到页面 {page_id or '当前页'}。",
                page_id=str(page_id or ""),
            )
        context = self._numeric_page_context(spec)
        actual_kind = self._page_input_kind(spec, context)
        if actual_kind is None:
            raise PluginActionError(
                ERROR_INPUT_UNAVAILABLE,
                "来源页面没有可读取的数值内容。",
                page_id=str(getattr(spec, "page_id", "") or ""),
            )
        if actual_kind != kind_text:
            raise PluginActionError(
                ERROR_WRONG_INPUT_KIND,
                f"动作需要 {kind_text} 输入，但来源页面是 {actual_kind}。",
                input_kind=kind_text,
                source_kind=actual_kind,
                page_id=str(getattr(spec, "page_id", "") or ""),
            )
        resolved_source_id, manager = self._numeric_source_id(source_id, spec)
        if kind_text == ACTION_KIND_CURVE:
            item = self._curve_input_from_page(plugin_id, spec, context, resolved_source_id, manager)
        elif kind_text == ACTION_KIND_CURVES:
            item = self._curves_input_from_page(plugin_id, spec, context, resolved_source_id, manager)
        else:
            item = self._map_input_from_page(plugin_id, spec, context, resolved_source_id, manager)
        data = np.asarray(item.data)
        if int(data.nbytes) > MAX_NUMERIC_INPUT_BYTES:
            raise PluginActionError(
                ERROR_RESOURCE_LIMIT,
                f"数值输入占用 {data.nbytes} 字节，超过上限 {MAX_NUMERIC_INPUT_BYTES}。",
                bytes=int(data.nbytes),
                limit=MAX_NUMERIC_INPUT_BYTES,
            )
        return item

    def _resolve_numeric_page_spec(self, page_id):
        page_key = str(page_id or "")
        window = self.window
        workspace = getattr(window, "left_workspace", None)
        spec = None
        if page_key and workspace is not None:
            getter = getattr(workspace, "page_by_id", None)
            if callable(getter):
                try:
                    spec = getter(page_key)
                except Exception:
                    spec = None
            if spec is None:
                specs = getattr(workspace, "page_specs", None)
                if isinstance(specs, Mapping):
                    spec = specs.get(page_key)
        if page_key and spec is None:
            manager = self._source_manager(window)
            if manager is not None:
                try:
                    owner = manager.owner_of(page_key)
                except Exception:
                    owner = None
                if owner is not None:
                    getter = getattr(window, "_session_page_by_id", None)
                    if callable(getter):
                        try:
                            fetch = getattr(manager, "get", None)
                            record = fetch(owner) if callable(fetch) else None
                            spec = getter(record if record is not None else owner, page_key)
                        except Exception:
                            spec = None
        if spec is None and not page_key and workspace is not None:
            getter = getattr(workspace, "current_spec", None)
            if callable(getter):
                try:
                    spec = getter()
                except Exception:
                    spec = None
            if spec is None:
                getter = getattr(workspace, "home_spec", None)
                if callable(getter):
                    try:
                        spec = getter()
                    except Exception:
                        spec = None
        return spec

    def _numeric_source_id(self, source_id, spec):
        manager = self._source_manager(self.window)
        if source_id:
            owner_of = getattr(manager, "owner_of", None) if manager is not None else None
            if callable(owner_of) and spec is not None:
                page_id = str(getattr(spec, "page_id", "") or "")
                try:
                    owner = owner_of(page_id)
                except Exception:
                    owner = None
                if owner is not None and str(owner) != str(source_id):
                    raise PluginActionError(
                        ERROR_INPUT_UNAVAILABLE,
                        "页面不属于指定的数据源。",
                        reason="source_page_mismatch",
                        source_id=str(source_id),
                        page_id=page_id,
                    )
            return str(source_id), manager
        if manager is not None:
            if spec is not None:
                try:
                    owner = manager.owner_of(getattr(spec, "page_id", ""))
                except Exception:
                    owner = None
                if owner:
                    return str(owner), manager
            active = getattr(manager, "active_id", None)
            if active:
                return str(active), manager
        return "", manager

    def _numeric_page_context(self, spec):
        window = self.window
        page_kind = str(getattr(spec, "page_kind", "") or "")
        specialized = {
            "plugin_curve": "_get_plugin_curve_context",
            "plugin_curves": "_get_plugin_curves_context",
            "plugin_map": "_get_plugin_map_context",
        }
        getter_name = specialized.get(page_kind)
        if getter_name:
            getter = getattr(window, getter_name, None)
            if callable(getter):
                try:
                    context = getter(spec)
                except Exception:
                    context = None
                if context is not None:
                    return context
        getter = getattr(window, "_compute_render_context", None)
        if callable(getter):
            try:
                context = getter(spec)
            except Exception:
                context = None
            if context is not None:
                return context
        workspace = getattr(window, "left_workspace", None)
        current = None
        if workspace is not None:
            getter = getattr(workspace, "current_spec", None)
            if callable(getter):
                try:
                    current = getter()
                except Exception:
                    current = None
        if current is not None and str(getattr(current, "page_id", "") or "") == str(getattr(spec, "page_id", "") or ""):
            return getattr(window, "current_render_context", None)
        context = getattr(window, "current_render_context", None)
        if context is not None and current is None:
            return context
        return None

    @staticmethod
    def _page_input_kind(spec, context):
        view = str(context.get("view") or "") if isinstance(context, Mapping) else ""
        if view == "1d":
            return ACTION_KIND_CURVE
        if view == "1d_comparison":
            return ACTION_KIND_CURVES
        if view in ("plugin_map", "2d"):
            return ACTION_KIND_MAP2D
        page_kind = str(getattr(spec, "page_kind", "") or "")
        if page_kind == "plugin_curve":
            return ACTION_KIND_CURVE
        if page_kind == "plugin_curves":
            return ACTION_KIND_CURVES
        if page_kind == "plugin_map":
            return ACTION_KIND_MAP2D
        params = getattr(spec, "params", None)
        if isinstance(params, Mapping):
            if "base_curve" in params:
                return ACTION_KIND_CURVE
            if "curves" in params:
                return ACTION_KIND_CURVES
            if "map" in params:
                return ACTION_KIND_MAP2D
        return None

    def _numeric_page_meta(self, plugin_id, spec, context, source_id, manager):
        page_id = str(getattr(spec, "page_id", "") or "")
        page_title = str(getattr(spec, "title", "") or "")
        if not page_title and isinstance(context, Mapping):
            page_title = str(context.get("title") or "")
        source_title = str(source_id or "")
        if manager is not None and source_id:
            try:
                session = manager.get(source_id)
                if session is not None:
                    source_title = str(getattr(session, "alias", "") or source_id)
            except Exception:
                pass
        return {
            "plugin_id": str(plugin_id or ""),
            "source_id": str(source_id or ""),
            "source_title": source_title,
            "page_id": page_id,
            "page_title": page_title,
            "snapshot_id": uuid.uuid4().hex,
            "data_generation": int(getattr(self.window, "shared_denoise_version", 0) or 0),
            "scope_id": str(getattr(spec, "data_scope_id", "full") or "full"),
        }

    def _curve_input_from_page(self, plugin_id, spec, context, source_id, manager):
        meta = self._numeric_page_meta(plugin_id, spec, context, source_id, manager)
        x_raw = None
        y_raw = None
        x_label = ""
        value_label = "Intensity"
        source_meta = {}
        if isinstance(context, Mapping) and "x_data" in context and "y_data" in context:
            if str(context.get("view") or "") in ("1d", ""):
                x_raw = context.get("x_data")
                y_raw = context.get("y_data")
                x_label = str(context.get("xlabel") or "")
                value_label = str(context.get("ylabel") or "Intensity")
                source_meta = {"view": "1d", "title": str(context.get("title") or "")}
        if x_raw is None:
            params = getattr(spec, "params", None)
            if isinstance(params, Mapping) and isinstance(params.get("base_curve"), Mapping):
                base = params["base_curve"]
                x_raw = base.get("x_data")
                y_raw = base.get("y_data")
                x_label = str(base.get("xlabel") or "")
                value_label = str(base.get("ylabel") or "Intensity")
                source_meta = {"view": "1d", "snapshot": "base_curve"}
        if x_raw is None or y_raw is None:
            raise PluginActionError(
                ERROR_INPUT_UNAVAILABLE, "一维曲线页面缺少 x / y 数据。", page_id=meta["page_id"]
            )
        try:
            x = np.asarray(x_raw, dtype=np.float64)
            y = np.asarray(y_raw, dtype=np.float64)
        except (TypeError, ValueError) as exc:
            raise PluginActionError(
                ERROR_INPUT_UNAVAILABLE, f"一维曲线页面不是数值数组：{exc}", page_id=meta["page_id"]
            ) from exc
        if x.ndim != 1 or y.ndim != 1 or x.size == 0 or x.size != y.size:
            raise PluginActionError(
                ERROR_INPUT_UNAVAILABLE,
                "一维曲线页面的 x / y 形状无效或长度不一致。",
                page_id=meta["page_id"],
            )
        axes = (
            NumericAxis(
                role="x",
                values=read_only_array(x),
                label=x_label or "x",
                unit="",
                source=SOURCE_FILE,
            ),
        )
        return NumericInput(
            kind=ACTION_KIND_CURVE,
            data=read_only_array(y),
            axes=axes,
            value_label=value_label,
            value_unit="",
            source=source_meta,
            **meta,
        )

    def _curves_input_from_page(self, plugin_id, spec, context, source_id, manager):
        meta = self._numeric_page_meta(plugin_id, spec, context, source_id, manager)
        x_raw = None
        rows_raw = []
        labels = []
        x_label = ""
        value_label = "Intensity"
        source_meta = {}
        if isinstance(context, Mapping) and str(context.get("view") or "") == "1d_comparison":
            raw_curves = context.get("curves") or ()
            if isinstance(raw_curves, (list, tuple)) and raw_curves:
                for item in raw_curves:
                    if not isinstance(item, Mapping):
                        raise PluginActionError(
                            ERROR_INPUT_UNAVAILABLE,
                            "曲线组页面含无效的曲线条目。",
                            page_id=meta["page_id"],
                        )
                    rows_raw.append((item.get("x_data"), item.get("y_data")))
                    labels.append(str(item.get("label") or item.get("title") or ""))
                x_label = str(context.get("xlabel") or "")
                value_label = str(context.get("ylabel") or "Intensity")
                source_meta = {"view": "1d_comparison", "curve_count": len(rows_raw)}
        if not rows_raw:
            params = getattr(spec, "params", None)
            if isinstance(params, Mapping) and "curves" in params:
                snapshot = None
                try:
                    from bandscope.app.plugin_result_pages import normalize_curves
                    snapshot = normalize_curves(params)
                except Exception:
                    snapshot = None
                if snapshot is not None:
                    x_raw = snapshot["x"]
                    for index, item in enumerate(snapshot["series"]):
                        rows_raw.append((snapshot["x"], item["y_data"]))
                        labels.append(str(item.get("label") or f"曲线 {index + 1}"))
                    x_label = str(snapshot.get("xlabel") or "")
                    value_label = str(snapshot.get("ylabel") or "Intensity")
                    source_meta = {"view": "1d_comparison", "snapshot": "curves"}
                elif isinstance(params.get("curves"), Mapping):
                    raw_spec = params["curves"]
                    series = raw_spec.get("series") or ()
                    if isinstance(series, (list, tuple)) and series:
                        for item in series:
                            if not isinstance(item, Mapping):
                                raise PluginActionError(
                                    ERROR_INPUT_UNAVAILABLE,
                                    "曲线组页面含无效的曲线条目。",
                                    page_id=meta["page_id"],
                                )
                            rows_raw.append((item.get("x_data"), item.get("y_data")))
                            labels.append(str(item.get("label") or ""))
                        x_label = str(raw_spec.get("xlabel") or "")
                        value_label = str(raw_spec.get("ylabel") or "Intensity")
                        source_meta = {"view": "1d_comparison", "snapshot": "curves"}
        if not rows_raw:
            raise PluginActionError(
                ERROR_INPUT_UNAVAILABLE, "曲线组页面缺少曲线数据。", page_id=meta["page_id"]
            )
        try:
            x = np.asarray(x_raw if x_raw is not None else rows_raw[0][0], dtype=np.float64)
        except (TypeError, ValueError) as exc:
            raise PluginActionError(
                ERROR_INPUT_UNAVAILABLE, f"曲线组 x 坐标不是数值数组：{exc}", page_id=meta["page_id"]
            ) from exc
        if x.ndim != 1 or x.size == 0:
            raise PluginActionError(
                ERROR_INPUT_UNAVAILABLE, "曲线组 x 坐标必须是一维非空数组。", page_id=meta["page_id"]
            )
        rows = []
        normalized_labels = []
        for index, (raw_x, raw_y) in enumerate(rows_raw):
            try:
                xi = np.asarray(raw_x, dtype=np.float64)
                yi = np.asarray(raw_y, dtype=np.float64)
            except (TypeError, ValueError) as exc:
                raise PluginActionError(
                    ERROR_INPUT_UNAVAILABLE,
                    f"曲线组第 {index + 1} 条曲线不是数值数组：{exc}",
                    page_id=meta["page_id"],
                ) from exc
            if xi.ndim != 1 or yi.ndim != 1 or xi.size != x.size or yi.size != x.size or not np.array_equal(xi, x):
                raise PluginActionError(
                    ERROR_INPUT_UNAVAILABLE,
                    "曲线组各条曲线必须共用同一条 x 坐标且与 y 等长。",
                    page_id=meta["page_id"],
                    index=index,
                )
            rows.append(yi)
            label = labels[index] if index < len(labels) and labels[index] else f"曲线 {index + 1}"
            normalized_labels.append(label)
        stacked = np.stack(rows, axis=0)
        axes = (
            NumericAxis(
                role="x",
                values=read_only_array(x),
                label=x_label or "x",
                unit="",
                source=SOURCE_FILE,
            ),
        )
        return NumericInput(
            kind=ACTION_KIND_CURVES,
            data=read_only_array(stacked),
            axes=axes,
            series_labels=tuple(normalized_labels),
            value_label=value_label,
            value_unit="",
            source=source_meta,
            **meta,
        )

    def _map_input_from_page(self, plugin_id, spec, context, source_id, manager):
        meta = self._numeric_page_meta(plugin_id, spec, context, source_id, manager)
        context_view = str(context.get("view") or "") if isinstance(context, Mapping) else ""
        x_raw = None
        y_raw = None
        data_raw = None
        x_label = "x"
        y_label = "y"
        x_unit = ""
        y_unit = ""
        value_label = "Intensity"
        value_unit = ""
        source_meta = {}
        if context_view == "plugin_map" and isinstance(context, Mapping):
            x_raw = context.get("x")
            y_raw = context.get("y")
            data_raw = context.get("data")
            x_label = str(context.get("xlabel") or "x")
            y_label = str(context.get("ylabel") or "y")
            x_unit = str(context.get("x_unit") or "")
            y_unit = str(context.get("y_unit") or "")
            x_label = PluginSession._strip_unit_suffix(x_label, x_unit)
            y_label = PluginSession._strip_unit_suffix(y_label, y_unit)
            value_label = str(context.get("value_label") or "Intensity")
            value_unit = str(context.get("value_unit") or "")
            source_meta = {"view": "plugin_map"}
        if data_raw is None:
            params = getattr(spec, "params", None)
            if isinstance(params, Mapping) and isinstance(params.get("map"), Mapping):
                snapshot = None
                try:
                    from bandscope.app.plugin_result_pages import normalize_map
                    snapshot = normalize_map(params)
                except Exception:
                    snapshot = None
                raw_map = params["map"]
                if snapshot is not None:
                    x_raw = snapshot["x"]
                    y_raw = snapshot["y"]
                    data_raw = snapshot["data"]
                    x_label = str(snapshot.get("xlabel") or "x")
                    y_label = str(snapshot.get("ylabel") or "y")
                    x_unit = str(snapshot.get("x_unit") or "")
                    y_unit = str(snapshot.get("y_unit") or "")
                    x_label = PluginSession._strip_unit_suffix(x_label, x_unit)
                    y_label = PluginSession._strip_unit_suffix(y_label, y_unit)
                    value_label = str(snapshot.get("value_label") or "Intensity")
                    value_unit = str(snapshot.get("value_unit") or "")
                else:
                    x_raw = raw_map.get("x")
                    y_raw = raw_map.get("y")
                    data_raw = raw_map.get("data")
                    x_label = str(raw_map.get("xlabel") or "x")
                    y_label = str(raw_map.get("ylabel") or "y")
                    x_unit = str(raw_map.get("x_unit") or "")
                    y_unit = str(raw_map.get("y_unit") or "")
                    x_label = PluginSession._strip_unit_suffix(x_label, x_unit)
                    y_label = PluginSession._strip_unit_suffix(y_label, y_unit)
                    value_label = str(raw_map.get("value_label") or "Intensity")
                    value_unit = str(raw_map.get("value_unit") or "")
                source_meta = {"view": "plugin_map", "snapshot": "map"}
        if data_raw is None and context_view == "2d" and isinstance(context, Mapping):
            try:
                data_ctx = np.asarray(context.get("data"), dtype=np.float64)
            except (TypeError, ValueError) as exc:
                raise PluginActionError(
                    ERROR_INPUT_UNAVAILABLE, f"二维页面数据不是数值数组：{exc}", page_id=meta["page_id"]
                ) from exc
            if data_ctx.ndim != 2 or data_ctx.size == 0:
                raise PluginActionError(
                    ERROR_INPUT_UNAVAILABLE, "二维页面数据不是二维数组。", page_id=meta["page_id"]
                )
            coords = context.get("coords") or {}
            plot_axes = context.get("plot_axes") or {}
            bounds = context.get("plot_logical_bounds") or {}
            x_key = str(plot_axes.get("x_key") or "")
            y_key = str(plot_axes.get("y_key") or "")
            x_values = self._slice_axis(
                coords.get(x_key), bounds.get("x_low"), bounds.get("x_up"), data_ctx.shape[0]
            )
            y_values = self._slice_axis(
                coords.get(y_key), bounds.get("y_low"), bounds.get("y_up"), data_ctx.shape[1]
            )
            if x_values is None or y_values is None:
                raise PluginActionError(
                    ERROR_INPUT_UNAVAILABLE,
                    "页面坐标与二维结果维度不一致。",
                    page_id=meta["page_id"],
                )
            data_ctx, x_values, y_values = PluginSession._display_orientation(
                data_ctx, x_values, y_values, context, self.window
            )
            _, x_unit_meta = self._coordinate_meta(self.window, x_key)
            _, y_unit_meta = self._coordinate_meta(self.window, y_key)
            core = getattr(self.window, "core", None)
            x_raw = x_values
            y_raw = y_values
            data_raw = data_ctx
            x_label = str(plot_axes.get("x_label") or x_key or "x")
            y_label = str(plot_axes.get("y_label") or y_key or "y")
            x_unit = str(x_unit_meta or "")
            y_unit = str(y_unit_meta or "")
            value_label = str(context.get("value_label") or getattr(core, "quantity_label", "") or "Intensity")
            value_unit = str(context.get("value_unit") or getattr(core, "quantity_unit", "") or "")
            source_meta = {
                "view": "2d",
                "plot_logical_bounds": copy.deepcopy(dict(bounds)),
                "slice_info": copy.deepcopy(dict(context.get("slice_info") or {})),
                "data_order": ANALYSIS_ARRAY_ORDER,
            }
        if x_raw is None or y_raw is None or data_raw is None:
            raise PluginActionError(
                ERROR_INPUT_UNAVAILABLE, "二维结果页面缺少 x / y / data。", page_id=meta["page_id"]
            )
        try:
            x = np.asarray(x_raw, dtype=np.float64)
            y = np.asarray(y_raw, dtype=np.float64)
            data = np.asarray(data_raw, dtype=np.float64)
        except (TypeError, ValueError) as exc:
            raise PluginActionError(
                ERROR_INPUT_UNAVAILABLE, f"二维结果不是数值数组：{exc}", page_id=meta["page_id"]
            ) from exc
        if (
            x.ndim != 1
            or y.ndim != 1
            or x.size == 0
            or y.size == 0
            or data.ndim != 2
            or data.shape != (x.size, y.size)
        ):
            raise PluginActionError(
                ERROR_INPUT_UNAVAILABLE,
                f"二维结果形状 {list(data.shape)} 与坐标（{int(x.size)}×{int(y.size)}）不一致。",
                page_id=meta["page_id"],
            )
        axes = (
            NumericAxis(
                role="x",
                values=read_only_array(x),
                label=x_label or "x",
                unit=x_unit,
                source=SOURCE_FILE if x_unit else SOURCE_INDEX,
            ),
            NumericAxis(
                role="y",
                values=read_only_array(y),
                label=y_label or "y",
                unit=y_unit,
                source=SOURCE_FILE if y_unit else SOURCE_INDEX,
            ),
        )
        return NumericInput(
            kind=ACTION_KIND_MAP2D,
            data=read_only_array(data),
            axes=axes,
            value_label=value_label or "Intensity",
            value_unit=value_unit,
            source=source_meta,
            **meta,
        )

    @staticmethod
    def _strip_unit_suffix(label, unit):
        text = str(label or "")
        unit_text = str(unit or "").strip()
        if unit_text and text.endswith(f" ({unit_text})"):
            trimmed = text[: -(len(unit_text) + 3)].strip()
            if trimmed:
                return trimmed
        return text

    def _source_quantity(self, manager, source_key):
        core = None
        if manager is not None:
            try:
                if manager.is_active(source_key):
                    core = getattr(self.window, "core", None)
                else:
                    session = manager.get(source_key)
                    if session is not None:
                        core = (getattr(session, "state", None) or {}).get("core")
            except Exception:
                core = None
        return (
            str(getattr(core, "quantity_label", "") or ""),
            str(getattr(core, "quantity_unit", "") or ""),
        )

    def _check_volume_resource_estimate(self, axes, output_kind):
        """Capture 前复用 agent_volume 的估算与检查；拒绝时带上完整估算。"""
        try:
            from bandscope.app import agent_volume
            from bandscope.agent.tools import Rejected
        except Exception as exc:
            raise PluginActionError(
                ERROR_RESOURCE_LIMIT,
                f"体数据资源估算入口不可用：{exc}",
                output_kind=str(output_kind or ""),
            ) from exc
        shape = tuple(int(np.asarray(axis.values).size) for axis in axes)
        if not shape or any(size <= 0 for size in shape):
            raise PluginActionError(
                ERROR_INPUT_UNAVAILABLE, "体数据输入窗口为空。", shape=list(shape)
            )
        roles = [str(axis.role) for axis in axes]
        wanted = list(
            VOLUME_ROLES_3D if output_kind == ACTION_KIND_VOLUME3D else VOLUME_ROLES_4D
        )
        output_roles = wanted if all(role in roles for role in wanted) else roles
        placeholder = np.broadcast_to(np.zeros(1, dtype=np.float32), shape)
        volume = {
            "data": placeholder,
            "axes": [{"role": str(axis.role), "values": axis.values} for axis in axes],
        }
        items = {"outputs": [{"axes": list(output_roles)}]}
        try:
            estimate = agent_volume.estimate_resources(volume, items, directory=None)
        except Exception as exc:
            raise PluginActionError(
                ERROR_RESOURCE_LIMIT,
                f"无法估算体数据任务资源：{type(exc).__name__}: {exc}",
                output_kind=str(output_kind or ""),
                shape=list(shape),
            ) from exc
        estimate = {str(key): value for key, value in dict(estimate).items()}
        try:
            agent_volume.check_resources(estimate)
        except Rejected as exc:
            details = copy.deepcopy(dict(getattr(exc, "details", {}) or {}))
            extra = {
                str(key): value
                for key, value in details.items()
                if key not in ("estimate", "reason")
            }
            raise PluginActionError(
                ERROR_RESOURCE_LIMIT,
                f"体数据任务超过资源上限：{getattr(exc, 'code', 'resource_limit')}",
                estimate=estimate,
                output_kind=str(output_kind or ""),
                reason=str(getattr(exc, "code", "resource_limit") or "resource_limit"),
                **extra,
            ) from exc
        if int(estimate.get("input_bytes", 0)) > MAX_NUMERIC_INPUT_BYTES:
            raise PluginActionError(
                ERROR_RESOURCE_LIMIT,
                f"体数据输入估算占用 {estimate['input_bytes']} 字节，超过上限 {MAX_NUMERIC_INPUT_BYTES}。",
                estimate=estimate,
                output_kind=str(output_kind or ""),
                kind="input",
                limit=MAX_NUMERIC_INPUT_BYTES,
                bytes=int(estimate["input_bytes"]),
            )
        if int(estimate.get("output_bytes", 0)) > MAX_NUMERIC_OUTPUT_BYTES:
            raise PluginActionError(
                ERROR_RESOURCE_LIMIT,
                f"体数据输出估算占用 {estimate['output_bytes']} 字节，超过上限 {MAX_NUMERIC_OUTPUT_BYTES}。",
                estimate=estimate,
                output_kind=str(output_kind or ""),
                kind="output",
                limit=MAX_NUMERIC_OUTPUT_BYTES,
                bytes=int(estimate["output_bytes"]),
            )
        return estimate

    def _capture_volume_input(
        self, plugin_id, kind, source_id, page_id, ranges, frames, reference_frames,
        *, output_kind=None,
    ):
        manager = self._source_manager(self.window)
        if manager is None:
            raise PluginActionError(
                ERROR_INPUT_UNAVAILABLE,
                "当前窗口没有可读取体数据的数据源管理。",
                input_kind=kind,
            )
        source_key = str(source_id or "") or str(getattr(manager, "active_id", "") or "")
        if not source_key:
            raise PluginActionError(
                ERROR_INPUT_UNAVAILABLE, "没有可读取体数据的数据源。", input_kind=kind
            )
        if page_id:
            owner_of = getattr(manager, "owner_of", None)
            if callable(owner_of):
                try:
                    owner = owner_of(page_id)
                except Exception:
                    owner = None
                if owner is not None and str(owner) != source_key:
                    raise PluginActionError(
                        ERROR_INPUT_UNAVAILABLE,
                        "页面不属于指定的数据源。",
                        reason="source_page_mismatch",
                        input_kind=kind,
                        source_id=source_key,
                        page_id=str(page_id),
                    )
        try:
            from bandscope.app import volume_source as volume_source_module
            from bandscope.agent.tools import Rejected
        except Exception as exc:
            raise PluginActionError(
                ERROR_INPUT_UNAVAILABLE, f"体数据读取入口不可用：{exc}", input_kind=kind
            ) from exc
        try:
            source_manager, session = volume_source_module._session(self.window, source_key)
            core = volume_source_module._core(self.window, source_manager, session)
            source_data, axes_raw = volume_source_module._volume(core)
            chosen_lists = volume_source_module._ranges(ranges, axes_raw)
        except Rejected as exc:
            code = getattr(exc, "code", "source_unavailable") or "source_unavailable"
            details = copy.deepcopy(getattr(exc, "details", {}) or {})
            raise PluginActionError(
                ERROR_INPUT_UNAVAILABLE,
                f"无法读取体数据输入：{code}",
                input_kind=kind,
                source_id=source_key,
                reason=code,
                details=details,
            ) from exc
        except PluginActionError:
            raise
        except Exception as exc:
            raise PluginActionError(
                ERROR_INPUT_UNAVAILABLE,
                f"无法读取体数据输入：{type(exc).__name__}: {exc}",
                input_kind=kind,
                source_id=source_key,
            ) from exc
        if source_manager is not None:
            manager = source_manager
        axes_raw = [dict(axis) for axis in (axes_raw or ())]
        roles = [str(axis.get("role") or "") for axis in axes_raw]
        expected_roles = list(VOLUME_ROLES_3D if kind == ACTION_KIND_VOLUME3D else VOLUME_ROLES_4D)
        if roles != expected_roles:
            source_kind = ACTION_KIND_VOLUME4D if "T" in roles else ACTION_KIND_VOLUME3D
            raise PluginActionError(
                ERROR_WRONG_INPUT_KIND,
                f"动作需要 {kind} 体数据，但来源是 {source_kind}。",
                input_kind=kind,
                source_kind=source_kind,
                source_id=source_key,
                roles=roles,
            )
        effective = {}
        for role in roles:
            pair = chosen_lists.get(role) if isinstance(chosen_lists, Mapping) else None
            if pair is None:
                raise PluginActionError(
                    ERROR_INPUT_UNAVAILABLE, f"体数据输入缺少轴 {role} 的范围。", input_kind=kind
                )
            try:
                low, high = int(pair[0]), int(pair[1])
            except (TypeError, ValueError, IndexError) as exc:
                raise PluginActionError(
                    ERROR_INPUT_UNAVAILABLE, f"体数据轴 {role} 的范围无效。", input_kind=kind
                ) from exc
            effective[str(role)] = (low, high)
        full_shape = tuple(
            int(np.asarray(axis.get("values")).reshape(-1).size) for axis in axes_raw
        )
        source_data = np.asarray(source_data)
        if source_data.ndim != len(roles) or tuple(int(v) for v in source_data.shape) != full_shape:
            raise PluginActionError(
                ERROR_INPUT_UNAVAILABLE,
                "体数据源数组形状与轴长度不一致。",
                input_kind=kind,
                source_id=source_key,
            )
        frames_tuple = ()
        reference_tuple = ()

        def frame_list(value, field):
            if isinstance(value, (str, bytes, Mapping)):
                raise PluginActionError(
                    ERROR_INVALID_BINDING, f"{field} 必须是整数序列。", field=field
                )
            try:
                items = list(value)
            except TypeError as exc:
                raise PluginActionError(
                    ERROR_INVALID_BINDING, f"{field} 必须是整数序列。", field=field
                ) from exc
            result = []
            for item in items:
                if isinstance(item, bool) or not isinstance(item, (int, np.integer)):
                    raise PluginActionError(
                        ERROR_INVALID_BINDING, f"{field} 只能包含整数帧号。", field=field
                    )
                result.append(int(item))
            if not result:
                raise PluginActionError(
                    ERROR_INVALID_BINDING, f"{field} 不能为空。", field=field
                )
            if len(set(result)) != len(result):
                raise PluginActionError(
                    ERROR_INVALID_BINDING, f"{field} 不能包含重复帧号。", field=field
                )
            return sorted(result)

        if kind == ACTION_KIND_VOLUME3D:
            if frames not in (None, (), []) or reference_frames not in (None, (), []):
                raise PluginActionError(
                    ERROR_INVALID_BINDING,
                    "三维体数据输入不支持 frames / reference_frames。",
                    input_kind=kind,
                )
        else:
            t_axis_index = roles.index("T")
            t_values_full = np.asarray(
                axes_raw[t_axis_index].get("values"), dtype=np.float64
            ).reshape(-1)
            offset, high = effective.get("T", (0, int(t_values_full.size) - 1))
            requested_frames = frame_list(frames, "frames") if frames is not None else None
            if requested_frames is None:
                actual_frames = list(range(offset, high + 1))
            else:
                for frame in requested_frames:
                    if frame < offset or frame > high:
                        raise PluginActionError(
                            ERROR_INVALID_BINDING,
                            f"帧号 {frame} 超出允许范围 {offset}~{high}。",
                            field="frames",
                            frame=frame,
                            minimum=offset,
                            maximum=high,
                        )
                actual_frames = requested_frames
            requested_reference = (
                frame_list(reference_frames, "reference_frames")
                if reference_frames is not None
                else []
            )
            for frame in requested_reference:
                if frame not in actual_frames:
                    raise PluginActionError(
                        ERROR_INVALID_BINDING,
                        f"参考帧 {frame} 不在本次选中的扫描帧内。",
                        field="reference_frames",
                        frame=frame,
                        frames=list(actual_frames),
                    )
            frames_tuple = tuple(actual_frames)
            reference_tuple = tuple(requested_reference)
        axes = []
        window_shape = []
        for position, role in enumerate(roles):
            values_full = np.asarray(
                axes_raw[position].get("values"), dtype=np.float64
            ).reshape(-1)
            low, high = effective[role]
            if role == "T":
                selected = values_full[np.asarray(frames_tuple, dtype=np.int64)]
                values = np.array(selected, dtype=np.float64, copy=True).reshape(-1)
            else:
                values = np.array(values_full[low : high + 1], dtype=np.float64, copy=True).reshape(-1)
            window_shape.append(int(values.size))
            axes.append(
                NumericAxis(
                    role=str(axes_raw[position].get("role") or role),
                    values=read_only_array(values),
                    label=str(axes_raw[position].get("label") or ""),
                    unit=str(axes_raw[position].get("unit") or ""),
                    source=str(axes_raw[position].get("source") or SOURCE_INDEX),
                )
            )
        # 估算必须在构造输入/读取任何块之前完成；超限直接返回 resource_limit 与估算明细。
        estimate = self._check_volume_resource_estimate(axes, output_kind or kind)
        reader = _LazyVolumeReader(
            source_data,
            roles,
            effective,
            window_shape,
            frames=frames_tuple if kind == ACTION_KIND_VOLUME4D else None,
        )
        value_label, value_unit = self._source_quantity(manager, source_key)
        source_title = source_key
        try:
            session_obj = manager.get(source_key) if manager is not None else None
            if session_obj is not None:
                source_title = str(getattr(session_obj, "alias", "") or source_key)
        except Exception:
            pass
        page_title = ""
        if page_id:
            spec = self._resolve_numeric_page_spec(page_id)
            if spec is not None:
                page_title = str(getattr(spec, "title", "") or "")
        source_meta = {
            "axis_roles": list(roles),
            "ranges": {role: [int(pair[0]), int(pair[1])] for role, pair in effective.items()},
            "frames": [int(frame) for frame in frames_tuple],
            "reference_frames": [int(frame) for frame in reference_tuple],
            "volume_kind": kind,
            "estimate": copy.deepcopy(estimate),
            "lazy": True,
        }
        return NumericInput(
            kind=kind,
            data=None,
            axes=tuple(axes),
            value_label=value_label,
            value_unit=value_unit,
            plugin_id=str(plugin_id or ""),
            source_id=str(source_key),
            source_title=source_title,
            page_id=str(page_id or ""),
            page_title=page_title,
            snapshot_id=uuid.uuid4().hex,
            data_generation=int(getattr(self.window, "shared_denoise_version", 0) or 0),
            scope_id="full",
            frames=frames_tuple,
            reference_frames=reference_tuple,
            ranges=dict(effective),
            scan_axis=None,
            source=source_meta,
            volume_reader=reader,
        )


    # ------------------------------------------------------------------
    # 能力 6：派生结果与插件设置（API 3）
    # ------------------------------------------------------------------
    @property
    def derived(self) -> DerivedPageController:
        return self._derived

    def integration_actions(self) -> List[tuple]:
        """插件注册的创建动作：``(稳定键, 展示文本, 权重)``。"""
        return self._derived.integration_actions()

    def can_freeze_source(self, spec) -> bool:
        """只读检查页面能否作为派生来源，供创建菜单按需过滤。"""
        return self._derived.can_freeze_source(spec)

    def invoke_integration_action(self, plugin_id: str, action_id: str):
        """执行插件创建动作；失败时宿主已提示用户并返回 None。"""
        return self._derived.invoke_action(plugin_id, action_id)

    def derived_render_context(self, spec):
        """派生结果页的渲染上下文（同步计算 + 缓存 + 失败回退）。"""
        return self._derived.derived_context(spec)

    def invalidate_derived_page(self, page_id: str) -> None:
        self._derived.invalidate_page(page_id)

    def derived_plugin_owners(self):
        """当前已加载、声明派生能力的插件：``[(plugin_id, 展示名)]``。"""
        owners = []
        for record in self.manager.ready_plugins():
            if self._derived.is_derived_plugin(record):
                owners.append(
                    (record.plugin_id, str(getattr(record.manifest, "name", "") or record.plugin_id))
                )
        return owners

    def derived_defaults(self, plugin_id: str) -> Dict[str, object]:
        return dict(self._derived.defaults_store.load(str(plugin_id)))

    def save_derived_defaults(self, plugin_id: str, values) -> None:
        self._derived.defaults_store.save(str(plugin_id), dict(values or {}))

    def current_derived_page(self, plugin_id: str):
        return self._derived.current_derived_page(str(plugin_id))

    def update_current_derived_page(self, plugin_id: str, params) -> bool:
        ok, message = self._derived.apply_params_to_current_page(str(plugin_id), params)
        self.notify(message, level="info" if ok else "warning")
        return ok

    # -- 插件设置（插件管理条目后的设置入口） ---------------------------
    def settings_plugin_ids(self) -> List[str]:
        """提供设置界面的已加载插件（按能力判定，不识别具体插件 ID）。"""
        return [
            record.plugin_id
            for record in self.manager.ready_plugins()
            if self._derived.is_settings_plugin(record) and self.record_is_open(record)
        ]

    def create_settings_panel(self, plugin_id: str):
        """创建（或复用）插件的设置面板；失败返回 None 并记录原因。"""
        key = str(plugin_id)
        existing = self._settings_panels.get(key)
        if existing is not None:
            return existing
        kind, reason = self.plugin_lifecycle(key)
        if kind != "running":
            self._failed[key] = reason
            return None
        record = self.manager.record(key)
        instance = getattr(record, "instance", None) if record is not None else None
        if instance is None:
            return None
        try:
            panel = instance.create_settings_panel(self.host_for(key))
        except Exception as exc:
            self._failed[key] = f"设置面板创建失败：{type(exc).__name__}: {exc}"
            return None
        if panel is not None:
            self._settings_panels[key] = panel
            self._settings_panel_tokens[key] = self._current_token(key)
        return panel

    def release_settings_panel(self, plugin_id: str, *, panel=None) -> None:
        """释放设置面板；给出 ``panel`` 时只摘它自己。

        旧窗口的延迟关闭事件按插件 ID 找面板：没有这层核对，它会摘掉新实例的面板。
        """
        key = str(plugin_id)
        current = self._settings_panels.get(key)
        if current is None:
            return
        if panel is not None and current is not panel:
            return
        self._settings_panels.pop(key, None)
        self._settings_panel_tokens.pop(key, None)

    def settings_panel_is_current(self, plugin_id: str, panel) -> bool:
        """这个面板是不是仍登记在该插件当前实例名下（所有者校验）。"""
        return panel is not None and self._settings_panels.get(str(plugin_id)) is panel

    def register_settings_dialog(self, dialog) -> None:
        """登记一个打开着的设置对话框（弱引用）；替换实例时按所有者关闭。"""
        try:
            reference = weakref.ref(dialog)
        except TypeError:
            return
        self._settings_dialogs[id(dialog)] = (
            str(getattr(dialog, "plugin_id", "") or ""), reference
        )

    def unregister_settings_dialog(self, dialog) -> None:
        self._settings_dialogs.pop(id(dialog), None)

    def _close_settings_dialogs_for(self, plugin_id: str, panel) -> None:
        """关闭属于该插件（且面板就是 ``panel``）的设置对话框。

        没有给出面板时只关面板已不在登记里的旧窗口：当前实例的窗口不动。
        """
        registered = self._settings_panels.get(str(plugin_id))
        for key, (owner_id, reference) in list(self._settings_dialogs.items()):
            dialog = reference()
            if dialog is None:
                self._settings_dialogs.pop(key, None)
                continue
            if owner_id != plugin_id:
                continue
            current = getattr(dialog, "panel", None)
            if callable(current):
                current = current()
            if panel is not None:
                if current is not panel:
                    continue
            elif registered is not None and current is registered:
                continue
            try:
                dialog.close()
            except RuntimeError:
                self._settings_dialogs.pop(key, None)
            except Exception:
                pass

    def plugin_settings_state(self, plugin_id: str) -> Dict[str, object]:
        """插件当前设置状态；面板未创建、插件未加载或正在替换时返回空字典。"""
        kind, _reason = self.plugin_lifecycle(str(plugin_id))
        if kind != "running":
            return {}
        record = self.manager.record(str(plugin_id))
        instance = getattr(record, "instance", None) if record is not None else None
        if instance is None:
            return {}
        try:
            state = instance.export_settings()
        except Exception as exc:
            self._failed[str(plugin_id)] = f"读取设置失败：{type(exc).__name__}: {exc}"
            return {}
        return dict(state or {})

    def restore_plugin_settings(self, plugin_id: str) -> None:
        """把保存的默认值灌回插件实例；面板在 create_settings_panel 时按它构建。"""
        key = str(plugin_id)
        kind, reason = self.plugin_lifecycle(key)
        if kind != "running":
            self._failed[key] = reason
            return
        record = self.manager.record(key)
        instance = getattr(record, "instance", None) if record is not None else None
        if instance is None:
            return
        try:
            instance.restore_settings(dict(self.derived_defaults(key)))
        except Exception as exc:
            self._failed[key] = f"恢复设置失败：{type(exc).__name__}: {exc}"

    def apply_settings_to_current_page(self, plugin_id: str):
        """「应用到当前结果页」：把插件当前设置提交到当前派生页（先验证后提交）。

        返回 ``(是否提交, 可展示的消息)``；其他页面保留各自参数。
        """
        key = str(plugin_id)
        kind, reason = self.plugin_lifecycle(key)
        if kind != "running":
            return False, reason
        state = self.plugin_settings_state(key)
        return self._derived.apply_params_to_current_page(key, state)

    # ------------------------------------------------------------------
    # 能力 2b：分析面板（只在二维结果页显示）
    # ------------------------------------------------------------------
    def mount_analysis_cards(self, page_render) -> None:
        """把分析面板挂到外观页的通用扩展卡片位；单卡失败不影响其他插件。"""
        self._page_render = page_render
        for record in self.manager.ready_plugins():
            if record.plugin_id in self._analysis_cards:
                continue
            if not self.is_analysis_plugin(record):
                continue
            message = self._mount_record(record, page_render, analysis_visible=False)
            if message:
                self._failed[record.plugin_id] = message
                self.manager.report_init_failure(record, message)
            else:
                self.manager.mark_healthy(record.plugin_id)

    def set_analysis_cards_visible(self, visible: bool, *, animate: bool = True) -> None:
        self._analysis_cards_visible = bool(visible)
        page_render = self._analysis_page()
        if page_render is None:
            return
        for plugin_id in self._analysis_cards:
            try:
                page_render.set_extension_card_visible(plugin_id, visible, animate=animate)
            except Exception:
                pass

    def analysis_card_ids(self) -> List[str]:
        return list(self._analysis_cards)

    def _analysis_page(self):
        window = self.window
        try:
            return getattr(window, "page_render", None)
        except RuntimeError:
            # 测试替身是未构造 QWidget 的裸 __new__ 实例：未知属性会触发 sip
            # RuntimeError，只从实例 __dict__ 取。
            payload = getattr(window, "__dict__", None)
            return payload.get("page_render") if isinstance(payload, dict) else None

    # ------------------------------------------------------------------
    # 实例替换（宿主内部入口）
    # ------------------------------------------------------------------
    def load_sandbox_plugin(self, directory, *, confirm=None):
        """首次试载。面板失败仍保留记录，允许用户修复目录后重试。"""
        if self._closing:
            raise PluginError("插件会话已关闭。")
        record = self.manager.load_sandbox(directory, confirm=confirm)
        result = InstanceReplacement(record.plugin_id)
        self._activate_instance(result, record)
        self.request_refresh(immediate=True)
        return result

    def _sandbox_target(self, plugin_id):
        if self._closing:
            raise PluginError("插件会话已关闭。")
        record = self.manager.sandbox_record(plugin_id)
        if record.plugin_id in self._replacements or record.plugin_id in self._retired:
            raise PluginError("上一个实例仍在退出，请等任务结束后再操作。")
        return record

    def reload_plugin(self, plugin_id, *, confirm=None, timeout_ms=INSTANCE_REPLACE_TIMEOUT_MS):
        record = self._sandbox_target(plugin_id)
        revision = self.manager.prepare_sandbox(
            record.source_dir, confirm=confirm, replacing=record.plugin_id)
        return self.replace_instance(record.plugin_id, lambda: self.manager.sandbox_candidate(revision),
                                     timeout_ms=timeout_ms)

    def unload_plugin(self, plugin_id, *, timeout_ms=INSTANCE_REPLACE_TIMEOUT_MS):
        record = self._sandbox_target(plugin_id)
        return self.replace_instance(record.plugin_id, _UNLOAD, timeout_ms=timeout_ms)

    def _remove_development_record(self, key):
        self._unloading.discard(key)
        self._failed.pop(key, None)
        self.manager.unload(key)
        self.request_refresh(immediate=True)

    def replace_instance(self, plugin_id, candidate, *, timeout_ms=INSTANCE_REPLACE_TIMEOUT_MS) -> InstanceReplacement:
        """用同 ID 的候选实例接替旧实例；返回这次替换的进度。

        ``candidate`` 是一个已通过兼容性检查的插件实例，或一个返回该实例的构造方法。
        替换分四步：封住旧入口并登记失效边界 → 请求取消并只等待目标实例正在执行的
        工作 → 按所有者释放资源并对旧实例调用一次 ``release()`` → 给新实例建独立句柄、
        按能力挂一份面板并送入当前上下文。等待期间界面保持响应；超时只报告该插件仍在
        退出，旧实例留着安全收尾，等任务真正结束后可以重试。
        """
        key = str(plugin_id or "")
        record = self.manager.record(key)
        if record is None:
            return InstanceReplacement(key, state="rejected", message=f"插件「{key}」没有登记记录。")
        if key in self._replacements:
            # 重复请求：既不重复释放，也不产生第二份面板。
            return InstanceReplacement(
                key, state="rejected",
                message=f"插件「{key}」正在替换实例，请等这次替换结束后再试。",
            )
        if candidate is _UNLOAD:
            self.manager.sandbox_record(key)
            self._unloading.add(key)
        elif candidate is None or not (
            callable(candidate) or callable(getattr(candidate, "create_panel", None))
        ):
            return InstanceReplacement(
                key, state="rejected", message="候选实例无效：需要插件实例或构造方法。",
            )
        slot = self._slot_for(key)
        retired = self._retired.get(key)
        if slot is not None and retired is not None and slot is not retired:
            return InstanceReplacement(
                key, state="rejected", message=f"插件「{key}」上一次替换还没有收尾。",
            )
        if slot is not None and retired is None:
            # 先登记失效边界，再请求取消：之后的信号、句柄与面板都按这个标识作废。
            slot.sealed = True
            self._retired[key] = slot
            self._analysis_runner.cancel_owner(key, slot.token)
            self._numeric_runner.cancel_owner(key, slot.token)
        # 记录上还挂着同一个已封口的旧实例就是超时后的重试：再等它一次，不重复取消。
        waiting = retired if retired is not None else slot
        replacement = InstanceReplacement(
            plugin_id=key,
            old_token=waiting.token if waiting is not None else "",
            candidate=candidate,
            deadline=time.monotonic() + max(0, int(timeout_ms)) / 1000.0,
        )
        if waiting is not None and (
            self._analysis_runner.owner_active(waiting.token)
            or self._numeric_runner.owner_active(waiting.token)
        ):
            self._replacements[key] = replacement
            self._start_replace_timer()
            return replacement
        self._finish_replacement(replacement)
        return replacement

    def poll_replacements(self) -> None:
        """推进替换与旧实例收尾（定时器与测试都走这里）。"""
        now = time.monotonic()
        for key, slot in list(self._retired.items()):
            active = (
                self._analysis_runner.owner_active(slot.token)
                or self._numeric_runner.owner_active(slot.token)
            )
            replacement = self._replacements.get(key)
            if replacement is not None:
                if not active:
                    self._finish_replacement(replacement)
                elif now >= replacement.deadline:
                    self._replacements.pop(key, None)
                    replacement.state = "timeout"
                    replacement.message = (
                        f"插件「{key}」仍在退出：上一个分析任务没有结束，暂不替换；"
                        "等它结束后可以重试。"
                    )
                    if key in self._unloading:
                        replacement.message = f"插件「{key}」卸载等待超时，任务结束后将自动清理。"
                    self._failed[key] = replacement.message
                    self.notify(replacement.message, level="warning")
            elif not active:
                # 没有等待中的替换：任务已退出，按所有者收尾并释放旧实例。
                self._retired.pop(key, None)
                self._teardown_instance(key, slot)
                if key in self._unloading:
                    self._remove_development_record(key)
                    continue
                self._failed.pop(key, None)
                record = self.manager.record(key)
                reason = getattr(record, "load_error", "") or "上一个实例已退出并释放，等待重新挂载。"
                self.manager.mark_not_running(key, reason)
                if getattr(record, "origin", "") == "sandbox":
                    self.request_refresh(immediate=True)
        if not self._retired and not self._replacements:
            self._stop_replace_timer()

    def _start_replace_timer(self) -> None:
        if self._replace_timer is None:
            if QCoreApplication.instance() is None:
                return  # 没有事件循环：等调用方自己轮询 poll_replacements()。
            timer = QTimer()
            timer.setInterval(INSTANCE_REPLACE_POLL_MS)
            timer.timeout.connect(self.poll_replacements)
            self._replace_timer = timer
        if not self._replace_timer.isActive():
            self._replace_timer.start()

    def _stop_replace_timer(self) -> None:
        timer = self._replace_timer
        if timer is not None:
            timer.stop()

    def _finish_replacement(self, replacement: InstanceReplacement) -> None:
        """旧任务已退出：按所有者释放旧实例，再挂载候选实例。"""
        key = replacement.plugin_id
        self._replacements.pop(key, None)
        slot = self._retired.pop(key, None)
        if slot is not None:
            self._teardown_instance(key, slot)
        record = self.manager.record(key)
        if record is None:
            replacement.state = "failed"
            replacement.message = f"插件「{key}」没有登记记录。"
            return
        if replacement.candidate is _UNLOAD:
            self._remove_development_record(key)
            replacement.state = "completed"
            return
        try:
            instance = self._build_candidate(replacement.candidate)
        except Exception as exc:
            self._fail_candidate(key, None, f"候选实例构造失败：{type(exc).__name__}: {exc}")
            replacement.state = "failed"
            replacement.message = self._failed.get(key, "")
            return
        if not getattr(instance, "plugin_id", ""):
            instance.plugin_id = key
        if getattr(instance, "manifest", None) is None:
            instance.manifest = record.manifest
        try:
            self.manager.adopt_instance(key, instance, manifest=getattr(instance, "manifest", None))
        except Exception as exc:
            self._fail_candidate(key, instance, f"候选实例挂载失败：{type(exc).__name__}: {exc}")
            replacement.state = "failed"
            replacement.message = self._failed.get(key, "")
            return
        self._activate_instance(replacement, record)
        if record.origin == "sandbox":
            self.request_refresh(immediate=True)

    def _activate_instance(self, replacement, record):
        key = record.plugin_id
        instance = record.instance
        new_slot = _InstanceSlot(key, uuid.uuid4().hex, instance)
        self._slots[key] = new_slot
        self._hosts[key] = self._new_bridge(key, new_slot.token)
        self._failed.pop(key, None)
        self._derived.invalidate_plugin(key)
        page_render = self._page_render if self._page_render is not None else self._analysis_page()
        message = ""
        if not self._derived.is_derived_plugin(record):
            message = self._mount_record(record, page_render, analysis_visible=self._analysis_cards_visible)
        if not message:
            try:
                instance.on_context_changed(self._context)
            except Exception as exc:
                message = f"上下文交接失败：{type(exc).__name__}: {exc}"
                if record.origin != "sandbox":
                    self._failed[key] = message
                    message = ""
        if message:
            # 挂载中途失败：回收新实例已创建的资源，本会话记为未运行并保留原因。
            new_slot.sealed = True
            self._analysis_runner.cancel_owner(key, new_slot.token)
            if self._analysis_runner.owner_active(new_slot.token):
                record.load_error = message
                self._retired[key] = new_slot
                self._start_replace_timer()
            else:
                self._teardown_instance(key, new_slot)
                self.manager.mark_not_running(key, f"本会话未运行：{message}")
            self._failed[key] = message
            replacement.state = "failed"
            replacement.message = message
            return
        replacement.state = "completed"
        replacement.new_token = new_slot.token

    @staticmethod
    def _build_candidate(candidate):
        """候选可以是实例本身，也可以是返回实例的构造方法。"""
        if callable(getattr(candidate, "create_panel", None)):
            return candidate
        if callable(candidate):
            instance = candidate()
            if callable(getattr(instance, "create_panel", None)):
                return instance
            raise TypeError("构造方法没有返回插件实例。")
        raise TypeError("候选实例无效：需要插件实例或构造方法。")

    def _fail_candidate(self, plugin_id: str, instance, message: str) -> None:
        """候选没挂上：释放它（恰好一次），把插件记为本会话未运行并保留原因。"""
        key = str(plugin_id)
        record = self.manager.record(key)
        foreign = getattr(record, "instance", None) if record is not None else None
        for leftover in (instance, foreign):
            if leftover is None:
                continue
            self.manager.retire_instance(key, leftover)
            self.manager.release_retired(leftover)
        if getattr(record, "origin", "") == "sandbox":
            self.manager.clear_sandbox_modules(key)
            self.request_refresh(immediate=True)
        self.manager.mark_not_running(key, f"本会话未运行：{message}")
        self._failed[key] = message

    def _teardown_instance(self, plugin_id: str, slot: _InstanceSlot) -> None:
        """按所有者释放一个实例占用的宿主资源，然后对它调用一次 ``release()``。

        卡片、设置窗口、叠加层与派生缓存都按实例标识摘除；已生成的分析结果页保留。
        """
        key = str(plugin_id)
        instance = slot.instance
        token = slot.token
        # 外观与分析卡片：只摘属于这个实例的那一张。
        if self._card_tokens.get(key) == token:
            page_render = self._page_render if self._page_render is not None else self._analysis_page()
            if page_render is not None:
                self._remove_mounted_card(page_render, key)
            self._cards.pop(key, None)
            self._analysis_cards.pop(key, None)
            self._card_tokens.pop(key, None)
        # 设置面板与窗口：先把面板从登记里摘掉，旧窗口的延迟关闭事件就摘不掉新面板。
        panel = None
        if self._settings_panel_tokens.get(key) == token:
            panel = self._settings_panels.pop(key, None)
            self._settings_panel_tokens.pop(key, None)
        self._close_settings_dialogs_for(key, panel)
        if panel is not None:
            self._discard_panel(panel)
        # 入场 / 过渡 / 双视图迁移：复用各自的收尾逻辑（停表、撤观察者、恢复体素、清叠加层）。
        if self._intro is not None and self._intro.instance is instance:
            self._finish_volume_intro(completed=False)
        if self._transition is not None and self._transition.instance is instance:
            self._finish_volume_transition(completed=False)
        if self._migration is not None and self._migration.instance is instance:
            self._finish_volume_migration(completed=False)
        # 派生动作与派生页缓存失效；已生成的分析结果页保留。
        self._derived.invalidate_plugin(key)
        # 保留任务所有者标记，直到晚到信号被过滤；立即释放大数组和参数。
        for task_id, owner in self._task_owners.items():
            if owner == token:
                self._snapshots.pop(task_id, None)
                self._recipe_submissions.pop(task_id, None)
        for task_id, owner in list(self._numeric_owners.items()):
            if owner == token:
                self._numeric_contexts.pop(task_id, None)
                self._numeric_owners.pop(task_id, None)
        # 句柄与归属。
        bridge = self._hosts.get(key)
        if bridge is not None and bridge.instance_token == token:
            self._hosts.pop(key, None)
        if self._slots.get(key) is slot:
            self._slots.pop(key, None)
        # 记录与释放：恰好一次。
        self.manager.retire_instance(key, instance)
        self.manager.release_retired(instance)
        if getattr(self.manager.record(key), "origin", "") == "sandbox":
            self.manager.clear_sandbox_modules(key)

    # ------------------------------------------------------------------
    # 能力 6：体数据入场叠加层（API 5）
    # ------------------------------------------------------------------
    @staticmethod
    def is_intro_plugin(record) -> bool:
        """是否声明了入场叠加层能力。"""
        manifest = getattr(record, "manifest", None)
        capabilities = set(getattr(manifest, "capabilities", ()) or ())
        return set(INTRO_CAPABILITIES).issubset(capabilities)

    @property
    def intro_active(self) -> bool:
        """入场动画是否正在播放。"""
        return self._intro is not None

    def _intro_record(self, plugin_id: str = ""):
        """本次入场的插件：指定了 ID 就必须是它，否则取第一个声明该能力的。"""
        if plugin_id:
            record = self.manager.record(str(plugin_id))
            if self.record_is_open(record) and self.is_intro_plugin(record):
                return record
            return None
        for record in self.manager.ready_plugins():
            if self.is_intro_plugin(record) and self.record_is_open(record):
                return record
        return None

    def _intro_page_spec(self):
        try:
            workspace = self.window.left_workspace
            return workspace.current_spec() or workspace.home_spec()
        except Exception:
            return None

    @staticmethod
    def _intro_scene_token(volume_session) -> tuple:
        """场景指纹：体数据被重建或换帧后，入场必须结束，而不是继续对着旧目标画。"""
        return (
            int(getattr(volume_session, "rebuild_count", 0) or 0),
            int(getattr(volume_session, "data_update_count", 0) or 0),
        )

    def _target_surfaces(self):
        """当前要播放动画的那一套渲染面。

        真实宿主用 ``active_surfaces``（property）；测试替身没有该属性或它没绑画布时，
        回退到窗口级 ``plotter`` / ``volume_session``，保持旧替身可用。
        """
        window = self.window
        try:
            surfaces = getattr(window, "active_surfaces", None)
        except Exception:
            surfaces = None
        try:
            if surfaces is not None and getattr(surfaces, "plotter", None) is not None:
                return surfaces
            plotter = getattr(window, "plotter", None)
            volume_session = getattr(window, "volume_session", None)
        except Exception:
            return None
        if plotter is None and volume_session is None:
            return None
        return SimpleNamespace(
            view_id=None,
            plotter=plotter,
            volume_session=volume_session,
            intro_overlay=None,
            last_3d_spec=None,
        )

    @staticmethod
    def _overlay_base_size(spacing) -> float:
        sizes = [float(value) for value in spacing if float(value) > 0.0]
        return float(np.median(sizes)) if sizes else 1.0

    @staticmethod
    def _set_overlay_base_size(overlay, base: float) -> None:
        try:
            overlay.base_size = float(base) if float(base) > 0.0 else 1.0
        except Exception:
            pass

    def _cached_plotter_overlay(self, plotter):
        entry = self._plotter_overlays.get(id(plotter))
        if entry is None:
            return None
        owner, overlay = entry
        if owner is not plotter:
            self._plotter_overlays.pop(id(plotter), None)
            return None
        return overlay

    def begin_volume_intro(self, plugin_id: str = "") -> bool:
        """体数据就绪后启动入场叠加层；返回是否真的开始播放。

        几何、强度与显示映射都取自当前三维渲染会话，调用方只需要在体数据已经渲染
        进场景之后调用（主窗口放在新数据第一次三维渲染之后）。任何一步失败都只让
        这次入场不播放，不影响渲染。
        """
        self.cancel_volume_intro()
        self.cancel_volume_transition()
        self.cancel_volume_migration()
        record = self._intro_record(plugin_id)
        if record is None:
            return False
        # 启动时一次性捕获目标视图：运行期的每帧、收尾、观察者都只认这一套，
        # 之后切焦不会再读到另一个视图的画布或体渲染会话。
        surfaces = self._target_surfaces()
        plotter = getattr(surfaces, "plotter", None) if surfaces is not None else None
        volume_session = (
            getattr(surfaces, "volume_session", None) if surfaces is not None else None
        )
        if volume_session is None or not getattr(volume_session, "active", False):
            return False
        world_frame = getattr(volume_session, "world_frame", None)
        domain = getattr(volume_session, "domain", None)
        data = getattr(volume_session, "level_data", None)
        level_info = getattr(volume_session, "level_info", None)
        if world_frame is None or domain is None or data is None or not level_info:
            return False
        values = np.asarray(data)
        if values.ndim != 3 or values.size == 0:
            return False
        try:
            count = int(record.instance.volume_intro_point_count())
            duration = float(record.instance.volume_intro_duration())
        except Exception as exc:
            self._failed[record.plugin_id] = f"入场参数读取失败：{type(exc).__name__}: {exc}"
            return False
        if count <= 0 or duration <= 0.0:
            return False
        count = max(MIN_INTRO_POINTS, min(MAX_INTRO_POINTS, count))
        duration = max(MIN_INTRO_DURATION, min(MAX_INTRO_DURATION, duration))
        origin, spacing = world_frame()
        full_shape, data_bounds = domain()
        try:
            flat, weights = sample_intro_targets(
                values, level_info, count=count, seed=INTRO_SAMPLE_SEED
            )
        except Exception as exc:
            self._failed[record.plugin_id] = f"入场目标抽样失败：{type(exc).__name__}: {exc}"
            return False
        if flat.size == 0:
            return False
        targets = intro_world_positions(flat, values.shape, origin=origin, spacing=spacing)
        spec = self._intro_page_spec()
        source = VolumeIntroSource(
            plugin_id=record.plugin_id,
            source_token=uuid.uuid4().hex,
            page_id=str(getattr(spec, "page_id", "") or ""),
            page_title=str(getattr(spec, "title", "") or ""),
            full_shape=tuple(int(size) for size in full_shape),
            data_bounds=tuple(int(value) for value in data_bounds),
            shape=tuple(int(size) for size in values.shape),
            spacing=tuple(float(value) for value in spacing),
            origin=tuple(float(value) for value in origin),
            targets=read_only_array(targets, dtype=np.float32),
            weights=read_only_array(weights, dtype=np.float32),
            max_points=MAX_INTRO_POINTS,
        )
        overlay = self._ensure_intro_overlay(spacing, surfaces=surfaces, plotter=plotter)
        if overlay is None:
            return False
        cmap = self._intro_colormap()
        try:
            record.instance.on_volume_intro_started(source)
        except Exception as exc:
            self._failed[record.plugin_id] = f"入场准备失败：{type(exc).__name__}: {exc}"
            return False
        # 揭示通道在插件准备好之后才挂：挂上就是「真实体素全部不可见」，必须只在
        # 真的要播放时发生；之后任何一步失败都会走收尾把它还原。
        started = self._begin_intro_reveal(volume_session)
        if started is None:
            # 插件已经准备好了粒子：告诉它这次没有播放，让它把状态释放掉。
            try:
                record.instance.on_volume_intro_finished(source, completed=False)
            except Exception as exc:
                self._failed[record.plugin_id] = (
                    f"入场收尾失败：{type(exc).__name__}: {exc}"
                )
            return False
        reveal, baseline = started
        run = _IntroRun(
            plugin_id=record.plugin_id,
            instance=record.instance,
            source=source,
            duration=duration,
            started_at=None,
            scene_token=self._intro_scene_token(volume_session),
            view_id=getattr(surfaces, "view_id", None) if surfaces is not None else None,
            plotter=plotter,
            volume_session=volume_session,
            overlay=overlay,
            cmap=cmap,
            reveal=reveal,
            baseline=baseline,
            target_voxel_index=vtk_flat_indices(flat, values.shape),
        )
        self._intro = run
        # 预演帧：先向插件要第 0 帧，绑定到达场（KD 树）与落位亮度，再画出第一帧。
        # 这些都是一次性准备，必须在动画时钟开始走之前做完：放进第一帧里，画面会先
        # 停几百毫秒，再跳到被这段时间吃掉的进度之后。
        setup_started = time.perf_counter()
        first = self._intro_first_points(run)
        if first is not None:
            try:
                self._bind_intro_reveal(run, first)
            except Exception as exc:
                self._failed[record.plugin_id] = (
                    f"入场逐体素揭示失败：{type(exc).__name__}: {exc}"
                )
                self._finish_volume_intro(completed=False)
                first = None
        if first is not None:
            self._install_intro_observer(run)
            self._start_intro_timer()
            # 立刻画第一帧：否则这一轮渲染会先出现一帧既没有体素、也没有粒子的空场景。
            try:
                self._tick_volume_intro(first)
            except Exception as exc:
                print(f"Volume intro first frame failed: {exc}")
        # 预演帧就失败（插件抛错、点集无效、画不出来）时入场已经收尾：如实报告没有在播放。
        if self._intro is not run:
            return False
        run.preroll_ms = (time.perf_counter() - setup_started) * 1000.0
        run.started_at = time.perf_counter()
        return True

    def cancel_volume_intro(self) -> None:
        """立即结束入场（如果正在播放），并恢复真实体素的可见性。"""
        if self._intro is not None:
            self._finish_volume_intro(completed=False)

    def replay_volume_intro(self, plugin_id: str = "") -> bool:
        """对当前三维视图里的体数据重新播放一次入场叠加层。"""
        window = self.window
        stack = getattr(window, "left_display_stack", None)
        plotter = getattr(window, "plotter", None)
        if stack is not None and plotter is not None:
            try:
                if stack.currentWidget() is not plotter:
                    return False
            except Exception:
                pass
        elif self._context.view != "3d":
            return False
        return self.begin_volume_intro(plugin_id)

    def _ensure_intro_overlay(self, spacing, *, surfaces=None, plotter=None):
        """取目标画布专用的叠加层：测试注入的替身优先，否则按视图懒创建。

        注入的替身只有「没有绑定画布」或「正好绑定当前画布」时才复用，避免一条
        注入替身把两个视图的粒子混在同一个 actor 上。每次启动都按当前间距更新
        ``base_size``——不同数据的体素边长不同，沿用首次播放的值会让粒子尺寸失真。
        """
        if surfaces is None:
            surfaces = self._target_surfaces()
        if plotter is None and surfaces is not None:
            plotter = getattr(surfaces, "plotter", None)
        if plotter is None:
            plotter = getattr(self.window, "plotter", None)
        if plotter is None:
            return None
        base = self._overlay_base_size(spacing)
        injected = self._intro_overlay
        if injected is not None:
            bound = getattr(injected, "plotter", None)
            if bound is None or bound is plotter:
                self._set_overlay_base_size(injected, base)
                return injected
        overlay = getattr(surfaces, "intro_overlay", None) if surfaces is not None else None
        if overlay is not None:
            bound = getattr(overlay, "plotter", None)
            if bound is not None and bound is not plotter:
                overlay = None
        if overlay is None:
            overlay = self._cached_plotter_overlay(plotter)
        if overlay is None:
            try:
                from bandscope.rendering.volume_intro import VolumeIntroOverlay

                overlay = VolumeIntroOverlay(plotter, base_size=base)
            except Exception as exc:
                print(f"Volume intro overlay unavailable: {exc}")
                return None
            self._plotter_overlays[id(plotter)] = (plotter, overlay)
        if surfaces is not None:
            try:
                surfaces.intro_overlay = overlay
            except Exception:
                pass
        self._set_overlay_base_size(overlay, base)
        return overlay

    def _intro_first_points(self, run):
        """向插件要第 0 帧点集并校验；拿不到时收尾本次入场并返回 None。"""
        try:
            points = run.instance.volume_intro_frame(run.source, 0.0)
        except Exception as exc:
            self._failed[run.plugin_id] = f"入场帧生成失败：{type(exc).__name__}: {exc}"
            self._finish_volume_intro(completed=False)
            return None
        if points is None:
            self._finish_volume_intro(completed=False)
            return None
        try:
            return validate_volume_intro_points(points, max_points=run.source.max_points)
        except VolumeIntroError as exc:
            self._failed[run.plugin_id] = f"入场点集无效：{exc}"
            self._finish_volume_intro(completed=False)
            return None

    def _begin_intro_reveal(self, volume_session):
        """挂上逐体素揭示通道（第二分量全部写 0），返回 ``(通道, 基线不透明度)``。

        拿不到通道（体数据太大、VTK 接线失败）时返回 None，本次入场不播放：API 5
        的入场只有「粒子落位即点亮」这一种衔接，没有整层切换可以退回。
        """
        data = getattr(volume_session, "level_data", None)
        size = int(np.asarray(data).size) if data is not None else 0
        if size <= 0 or size > INTRO_REVEAL_MAX_VOXELS:
            print("Volume intro skipped: the volume is too large for the per-voxel reveal")
            return None
        reveal = None
        try:
            from bandscope.rendering.render_core import VolumeReveal

            reveal = VolumeReveal(volume_session, width=INTRO_REVEAL_WIDTH)
            baseline = reveal.begin()
        except Exception as exc:
            print(f"Volume intro reveal unavailable: {exc}")
            if reveal is not None:
                try:
                    reveal.finish()
                except Exception:
                    pass
            return None
        return reveal, baseline

    def _advance_intro_reveal(self, run, points, progress: float) -> bool:
        """把揭示推进到当前进度；第 0 帧先用插件给的落位进度绑定到达场。"""
        reveal = run.reveal
        if reveal is None:
            return True
        try:
            if not run.reveal_bound:
                self._bind_intro_reveal(run, points)
            reveal.advance(progress)
        except Exception as exc:
            self._failed[run.plugin_id] = f"入场逐体素揭示失败：{type(exc).__name__}: {exc}"
            return False
        return True

    def _bind_intro_reveal(self, run, points) -> None:
        """用第 0 帧的落位进度给每个可见体素定到达时间，并校准粒子落位亮度。"""
        source = run.source
        count = int(np.asarray(points.positions).shape[0])
        if count != source.point_count:
            raise VolumeIntroError(
                f"入场第 0 帧有 {count} 个点，与目标体素数 {source.point_count} 不一致。"
            )
        baseline = run.baseline
        if baseline is None:
            raise VolumeIntroError("入场揭示通道没有给出基线不透明度。")
        field = build_arrival_field(
            baseline,
            source.shape,
            origin=source.origin,
            spacing=source.spacing,
            targets=source.targets,
            landing=points.landing,
            width=INTRO_REVEAL_WIDTH,
            visible_threshold=INTRO_REVEAL_VISIBLE_THRESHOLD,
            distance_term=INTRO_REVEAL_DISTANCE_TERM,
        )
        run.reveal.bind(field.order, field.arrival, baseline)
        run.landing_alpha, run.landing_gain = self._intro_landing_alpha(run, baseline, field)
        run.baseline = None
        run.reveal_bound = True

    def _intro_landing_alpha(self, run, baseline, field):
        """每个粒子落位时的不透明度：按目标体素的基线不透明度换算，再整体校准。"""
        volume = getattr(getattr(run, "volume_session", None), "volume", None)
        unit = 0.0
        try:
            unit = float(volume.GetProperty().GetScalarOpacityUnitDistance())
        except Exception:
            unit = 0.0
        thickness = float(np.mean(np.asarray(run.source.spacing, dtype=np.float64)))
        targets = _intro_equivalent_opacity(baseline[run.target_voxel_index], thickness, unit)
        visible = _intro_equivalent_opacity(baseline[field.order], thickness, unit)
        gain = 1.0
        total_targets = float(targets.sum())
        total_visible = float(visible.sum())
        if total_targets > 0.0 and total_visible > total_targets:
            gain = min(INTRO_LANDING_GAIN_MAX, total_visible / total_targets)
        return np.clip(gain * targets, 0.0, 1.0).astype(np.float32), float(gain)

    def _intro_point_alpha(self, run, points, progress: float) -> np.ndarray:
        """每个粒子的不透明度：飞行亮度 → 落位时降到体素的等效不透明度 → 落位后淡出。"""
        # 落位进度按 float32 算（插件给的就是 float32）：逐点 alpha 每帧都要对全部
        # 粒子求值，转 float64 会多出一次拷贝和两倍大的临时数组。
        landing = np.asarray(points.landing, dtype=np.float32)
        fade = _intro_particle_fade(progress, landing)
        settle = _intro_landing_settle(progress, landing)
        base = run.landing_alpha
        if base is None or int(base.size) != int(landing.size):
            base = np.ones(landing.size, dtype=np.float32)
        alpha = np.float32(points.opacity) * fade * (np.float32(1.0) - settle + settle * base)
        return np.ascontiguousarray(alpha, dtype=np.float32)

    def _finish_intro_reveal(self, run) -> None:
        """摘掉揭示通道：恢复基线不透明度与入场前的渲染接线。"""
        reveal = run.reveal
        run.reveal = None
        run.baseline = None
        if reveal is None:
            return
        try:
            reveal.finish()
        except Exception as exc:
            print(f"Volume intro reveal restore failed: {exc}")
        # 摘掉通道之后补渲染一帧：否则屏幕上会一直留着揭示通道的最后一帧，直到下一次
        # 刷新才换回正常画面。必须画在本次运行绑定的那块画布上，不能画当前活动视图。
        render = getattr(getattr(run, "plotter", None), "render", None)
        if callable(render):
            try:
                render()
            except Exception as exc:
                print(f"Volume intro reveal repaint failed: {exc}")

    def intro_reveal_stats(self) -> Optional[dict]:
        """当前入场的逐体素揭示状态（验收脚本读取）；没有在播放时返回 None。"""
        run = self._intro
        if run is None or run.reveal is None:
            return None
        reveal = run.reveal
        frame_ms = run.frame_ms or []
        return {
            "bound": bool(run.reveal_bound),
            "visible_voxels": int(reveal.visible_count),
            "revealed_fraction": float(reveal.revealed_fraction),
            "landing_gain": float(run.landing_gain),
            "frames": len(frame_ms),
            "frame_ms_max": float(max(frame_ms)) if frame_ms else 0.0,
            "frame_ms_median": float(np.median(frame_ms)) if frame_ms else 0.0,
            "preroll_ms": float(run.preroll_ms),
            "force_points": bool(run.force_points),
        }

    def _start_intro_timer(self) -> None:
        timer = self._intro_timer
        if timer is None:
            timer = QTimer()
            timer.setInterval(INTRO_FRAME_INTERVAL_MS)
            timer.timeout.connect(self._tick_volume_intro)
            self._intro_timer = timer
        timer.start()

    def _stop_intro_timer(self) -> None:
        timer = self._intro_timer
        if timer is not None:
            timer.stop()

    def _tick_volume_intro(self, points=None) -> None:
        """一帧：按真实流逝时间算进度，向插件要点集，校验后点亮体素并画粒子。

        ``points`` 是入场开始时已经校验过的第 0 帧点集：宿主先用它绑定到达场，再
        画预演帧。预演帧不计入每帧耗时，动画时钟从它画完之后才开始走。
        """
        run = self._intro
        if run is None:
            self._stop_intro_timer()
            return
        volume_session = run.volume_session
        if (
            volume_session is None
            or not getattr(volume_session, "active", False)
            or self._intro_scene_token(volume_session) != run.scene_token
        ):
            self._finish_volume_intro(completed=False)
            return
        started = time.perf_counter()
        preroll = run.started_at is None
        if preroll:
            progress = 0.0
        else:
            progress = min(1.0, max(0.0, (started - run.started_at) / run.duration))
        if points is None:
            try:
                points = run.instance.volume_intro_frame(run.source, progress)
            except Exception as exc:
                self._failed[run.plugin_id] = f"入场帧生成失败：{type(exc).__name__}: {exc}"
                self._finish_volume_intro(completed=False)
                return
            if points is None:
                self._finish_volume_intro(completed=False)
                return
            try:
                points = validate_volume_intro_points(points, max_points=run.source.max_points)
            except VolumeIntroError as exc:
                self._failed[run.plugin_id] = f"入场点集无效：{exc}"
                self._finish_volume_intro(completed=False)
                return
        # 粒子落位即点亮：先按落位进度推进真实体素，再画还看得见的粒子。
        if not self._advance_intro_reveal(run, points, progress):
            self._finish_volume_intro(completed=False)
            return
        if not self._draw_intro_points(run, points, progress):
            self._finish_volume_intro(completed=False)
            return
        if not preroll:
            if run.frame_ms is None:
                run.frame_ms = []
            run.frame_ms.append((time.perf_counter() - started) * 1000.0)
            if len(run.frame_ms) > INTRO_FRAME_LOG_LIMIT:
                del run.frame_ms[: -INTRO_FRAME_LOG_LIMIT]
        if progress >= 1.0:
            self._finish_volume_intro(completed=True)

    def _draw_intro_points(self, run, points, progress: float) -> bool:
        """把这一帧还看得见的粒子画进场景；粒子全部淡出后撤掉叠加层。"""
        overlay = run.overlay
        volume_session = run.volume_session
        level_info = getattr(volume_session, "level_info", None)
        if overlay is None or not level_info:
            return False
        count = int(np.asarray(points.positions).shape[0])
        scalars = points.scalars if points.scalars is not None else np.ones(count, dtype=np.float32)
        try:
            from bandscope.rendering.volume_intro import MAX_CUBE_POINTS, intro_rgba

            rgba = intro_rgba(scalars, self._intro_colormap(run), level_info)
            rgba[:, 3] *= self._intro_point_alpha(run, points, progress)
        except Exception as exc:
            self._failed[run.plugin_id] = f"入场配色失败：{type(exc).__name__}: {exc}"
            return False
        alive = rgba[:, 3] > INTRO_OVERLAY_EPSILON
        if not bool(alive.any()):
            # 粒子全部落位并淡出：叠加层不再参与画面，只剩同一个体渲染器。
            if getattr(overlay, "active", True):
                try:
                    overlay.clear(render=True)
                except Exception as exc:
                    self._failed[run.plugin_id] = f"入场绘制失败：{exc}"
                    return False
            return True
        shape = "point" if run.force_points else points.shape
        started = time.perf_counter()
        try:
            overlay.show(
                points.positions[alive],
                rgba[alive],
                opacity=1.0,
                size=float(points.size),
                shape=shape,
                render=True,
                total=int(run.source.point_count),
            )
        except Exception as exc:
            self._failed[run.plugin_id] = f"入场绘制失败：{type(exc).__name__}: {exc}"
            return False
        elapsed = time.perf_counter() - started
        if (
            shape != "point"
            and int(run.source.point_count) <= MAX_CUBE_POINTS
            and run.started_at is not None
        ):
            # 立方体画不动了就降级成点精灵：后半段流畅比形状更重要。预演帧要建网格，
            # 那一次不算慢帧；粒子数超过立方体上限时本来就走点精灵，不参与计数。
            run.slow_frames = run.slow_frames + 1 if elapsed > INTRO_SLOW_FRAME_SECONDS else 0
            if run.slow_frames >= INTRO_SLOW_FRAME_LIMIT:
                run.force_points = True
        return True

    def _intro_colormap(self, run=None):
        """本次动画启动时捕获的色带；没有绑定时才回读当前页面。"""
        if run is not None:
            cmap = getattr(run, "cmap", None)
            if cmap:
                return cmap
        getter = getattr(getattr(self.window, "page_render", None), "get_selected_cmap", None)
        if getter is None:
            return "magma"
        try:
            return getter() or "magma"
        except Exception:
            return "magma"

    def _set_volume_visible(self, visible: bool, *, volume_session=None) -> None:
        if volume_session is None:
            volume_session = getattr(self.window, "volume_session", None)
        volume = getattr(volume_session, "volume", None)
        if volume is None:
            return
        try:
            volume.SetVisibility(bool(visible))
        except Exception:
            pass

    def _install_intro_observer(self, run) -> None:
        """用户在三维视图里一交互就跳过入场：视角操作不该被动画挡住。"""
        iren = getattr(getattr(run, "plotter", None), "iren", None)
        if iren is None:
            return
        try:
            run.observer_tag = iren.add_observer(
                "StartInteractionEvent", self._on_intro_interaction
            )
        except Exception:
            run.observer_tag = None

    def _remove_intro_observer(self, run) -> None:
        tag = run.observer_tag
        run.observer_tag = None
        if tag is None:
            return
        iren = getattr(getattr(run, "plotter", None), "iren", None)
        if iren is None:
            return
        for name in ("remove_observer", "RemoveObserver"):
            remover = getattr(iren, name, None)
            if remover is None:
                continue
            try:
                remover(tag)
                break
            except Exception:
                continue

    def _on_intro_interaction(self, *_args) -> None:
        self.cancel_volume_intro()

    def _finish_volume_intro(self, *, completed: bool) -> None:
        """收尾：停表、撤监听、恢复体素不透明度、清叠加层、恢复可见性，并通知插件一次。"""
        run = self._intro
        if run is None:
            return
        self._intro = None
        self._stop_intro_timer()
        self._remove_intro_observer(run)
        self._finish_intro_reveal(run)
        overlay = run.overlay
        run.overlay = None
        # 粒子全部淡出的那一帧已经撤掉叠加层：不要再清一次、多画一帧。
        if overlay is not None and getattr(overlay, "active", True):
            try:
                overlay.clear(render=True)
            except Exception:
                pass
        self._set_volume_visible(True, volume_session=run.volume_session)
        try:
            run.instance.on_volume_intro_finished(run.source, completed=completed)
        except Exception as exc:
            self._failed[run.plugin_id] = f"入场收尾失败：{type(exc).__name__}: {exc}"


    # ------------------------------------------------------------------
    # 能力 7：体数据过渡叠加层（API 5）
    # ------------------------------------------------------------------
    @staticmethod
    def is_transition_plugin(record) -> bool:
        """是否声明了体数据过渡叠加层能力。"""
        manifest = getattr(record, "manifest", None)
        capabilities = set(getattr(manifest, "capabilities", ()) or ())
        return set(TRANSITION_CAPABILITIES).issubset(capabilities)

    @property
    def transition_active(self) -> bool:
        """体数据过渡动画是否正在播放。"""
        return self._transition is not None

    def _transition_record(self, plugin_id: str = ""):
        """本次过渡的插件：指定了 ID 就必须是它，否则取第一个声明该能力的。"""
        if plugin_id:
            record = self.manager.record(str(plugin_id))
            if self.record_is_open(record) and self.is_transition_plugin(record):
                return record
            return None
        for record in self.manager.ready_plugins():
            if self.is_transition_plugin(record) and self.record_is_open(record):
                return record
        return None

    def can_play_volume_transition(self, kind: str = "") -> bool:
        """是否有就绪的过渡插件愿意播放 ``kind`` 方向；主窗口据此决定要不要捕获快照。

        ``"auto"`` 是装弹时的延迟判定标记：只要退场或吸回任一方向可以播放就返回
        True——真正的方向要等新页渲染出真实上下文之后才能按体素差集分派。
        """
        record = self._transition_record()
        if record is None:
            return False
        if not kind:
            return True
        if kind == TRANSITION_KIND_AUTO:
            for direction in TRANSITION_KINDS:
                try:
                    if int(record.instance.volume_transition_point_count(direction)) > 0:
                        return True
                except Exception:
                    continue
            return False
        try:
            return int(record.instance.volume_transition_point_count(kind)) > 0
        except Exception:
            return False

    def begin_volume_transition(self, kind: str, other, *, outgoing=None) -> bool:
        """在当前三维视图里播放一次体数据过渡；返回是否真的开始播放。

        ``kind`` 取 ``"exit"``（退场：被去掉的体素散出视野外）或 ``"enter"``（吸回：
        新出现的体素被吸回并逐体素点亮）。``other`` 是「另一侧」的最小上下文
        （``data`` / ``full_shape`` / ``data_bounds``）：退场时它是新页（当前渲染的
        就是它），吸回时它是刚离开的裁剪页。宿主用当前渲染上下文与它算出缺失体素
        掩码，按亮度抽样后交给插件；任何一步失败都只让这次过渡不播放。

        ``outgoing`` 是主窗口在换页之前捕获的上一页显示数组快照（见
        :meth:`_prepare_transition_morph`）；给出且两页的显示映射确实不同时启用
        显示映射滑移，否则按原有路径播放。

        ``kind="auto"`` 是主窗口的延迟判定载荷：``other`` 是上一页，当前渲染的是
        新页；这里用 :func:`diff_samples_masks` 自动分派为 ``"exit"`` / ``"enter"`` /
        ``"both"``。``"both"`` 只在同一条时间轴上同时播放退场与吸回粒子，插件侧仍然
        只收到既有的两个方向回调。
        """
        self.cancel_volume_intro()
        self.cancel_volume_transition()
        self.cancel_volume_migration()
        kind = str(kind)
        if kind != TRANSITION_KIND_AUTO and kind not in TRANSITION_KINDS:
            return False
        record = self._transition_record()
        if record is None:
            return False
        # 与入场相同：启动时锁定目标视图，运行期不再读窗口级画布 / 会话。
        surfaces = self._target_surfaces()
        plotter = getattr(surfaces, "plotter", None) if surfaces is not None else None
        volume_session = (
            getattr(surfaces, "volume_session", None) if surfaces is not None else None
        )
        if volume_session is None or not getattr(volume_session, "active", False):
            return False
        current = getattr(self.window, "current_render_context", None)
        if not isinstance(current, dict) or current.get("view") != "3d":
            return False
        level_info = getattr(volume_session, "level_info", None)
        world_frame = getattr(volume_session, "world_frame", None)
        if not level_info or world_frame is None:
            return False
        if kind == TRANSITION_KIND_AUTO:
            resolved = self._resolve_auto_transition(other, current)
            if resolved == TRANSITION_KIND_BOTH:
                # 兄弟裁剪页互切：退场与吸回各建一份来源，同步播放。
                return self._begin_both_transition(
                    record, surfaces, plotter, volume_session, current, other, outgoing
                )
            if resolved is None:
                return False
            kind = resolved
        try:
            count = int(record.instance.volume_transition_point_count(kind))
            duration = float(record.instance.volume_transition_duration(kind))
        except Exception as exc:
            self._failed[record.plugin_id] = f"过渡参数读取失败：{type(exc).__name__}: {exc}"
            return False
        if count <= 0 or duration <= 0.0:
            return False
        count = max(MIN_INTRO_POINTS, min(MAX_INTRO_POINTS, count))
        duration = max(MIN_INTRO_DURATION, min(MAX_INTRO_DURATION, duration))
        exiting = kind == TRANSITION_KIND_EXIT
        try:
            from bandscope.core.crop_model import minimal_spatial_bounds, missing_samples_mask

            full_ctx, reduced_ctx = (other, current) if exiting else (current, other)
            mask = missing_samples_mask(full_ctx, reduced_ctx)
            if mask is None:
                print(
                    "Volume transition skipped: the missing-voxel mask could not be computed"
                    " (full: full_shape=%s data_bounds=%s shape=%s;"
                    " reduced: full_shape=%s data_bounds=%s shape=%s)"
                    % (
                        full_ctx.get("full_shape"),
                        full_ctx.get("data_bounds"),
                        tuple(np.asarray(full_ctx["data"]).shape),
                        reduced_ctx.get("full_shape"),
                        reduced_ctx.get("data_bounds"),
                        tuple(np.asarray(reduced_ctx["data"]).shape),
                    )
                )
                return False
            if not bool(mask.any()):
                print("Volume transition skipped: no voxel differs between the two pages")
                return False
            full_data = np.asarray(full_ctx["data"])
            full_bounds = minimal_spatial_bounds(full_ctx)
            current_bounds = minimal_spatial_bounds(current)
            origin_new, spacing = world_frame()
            start = tuple(
                int(current_bounds[2 * axis]) - int(full_bounds[2 * axis]) for axis in range(3)
            )
            origin_full = shifted_origin(origin_new, start, spacing)
            seed = INTRO_SAMPLE_SEED + (1 if exiting else 2)
            flat, weights = sample_intro_targets(
                full_data, level_info, count=count, seed=seed, restrict=mask
            )
        except Exception as exc:
            self._failed[record.plugin_id] = f"过渡目标抽样失败：{type(exc).__name__}: {exc}"
            return False
        if flat.size == 0:
            print("Volume transition skipped: no sampleable voxels in the changed region")
            return False
        targets = intro_world_positions(
            flat, full_data.shape, origin=origin_full, spacing=spacing
        )
        morph = self._prepare_transition_morph(
            kind, other, outgoing, volume_session, current, full_ctx, reduced_ctx,
            mask, flat, full_data, full_bounds, current_bounds, spacing,
        )
        spec = self._intro_page_spec()
        source = VolumeIntroSource(
            plugin_id=record.plugin_id,
            source_token=uuid.uuid4().hex,
            page_id=str(getattr(spec, "page_id", "") or ""),
            page_title=str(getattr(spec, "title", "") or ""),
            full_shape=tuple(int(size) for size in tuple(full_ctx.get("full_shape") or full_data.shape)[:3]),
            data_bounds=tuple(int(value) for value in full_bounds),
            shape=tuple(int(size) for size in full_data.shape),
            spacing=tuple(float(value) for value in spacing),
            origin=tuple(float(value) for value in origin_full),
            targets=read_only_array(targets, dtype=np.float32),
            weights=read_only_array(weights, dtype=np.float32),
            max_points=MAX_INTRO_POINTS,
            kind=kind,
        )
        overlay = self._ensure_intro_overlay(spacing, surfaces=surfaces, plotter=plotter)
        if overlay is None:
            return False
        cmap = self._intro_colormap()
        try:
            record.instance.on_volume_transition_started(source)
        except Exception as exc:
            self._failed[record.plugin_id] = f"过渡准备失败：{type(exc).__name__}: {exc}"
            return False
        reveal = None
        baseline = None
        hidden = None
        target_voxel_index = None
        if not exiting:
            # 吸回：只有新出现的体素一开始不可见，其余保持基线。
            hidden = np.ascontiguousarray(mask.ravel(order="F"))
            target_voxel_index = vtk_flat_indices(flat, full_data.shape)
            started = self._begin_transition_reveal(volume_session, hidden)
            if started is None:
                try:
                    record.instance.on_volume_transition_finished(source, completed=False)
                except Exception as exc:
                    self._failed[record.plugin_id] = f"过渡收尾失败：{type(exc).__name__}: {exc}"
                return False
            reveal, baseline = started
        elif morph is not None and morph["glide"]:
            # 退场也挂揭示通道：承载映射滑移的整块写入。没有到达场，被去掉的体素
            # 在两侧数组里都是 0，全程不可见，由粒子代表。
            started = self._begin_transition_reveal(volume_session, morph["hidden_local"])
            if started is not None:
                reveal, _baseline = started
                hidden = morph["hidden_local"]
        run = _TransitionRun(
            plugin_id=record.plugin_id,
            instance=record.instance,
            source=source,
            kind=kind,
            duration=duration,
            started_at=None,
            scene_token=self._intro_scene_token(volume_session),
            view_id=getattr(surfaces, "view_id", None) if surfaces is not None else None,
            plotter=plotter,
            volume_session=volume_session,
            overlay=overlay,
            cmap=cmap,
            reveal=reveal,
            baseline=baseline,
            target_voxel_index=target_voxel_index,
            hidden=hidden,
            glide_window=TRANSITION_GLIDE_WINDOW[kind],
            particle_out=None if morph is None else morph["particle_out"],
            exit_alpha0=None if morph is None else morph["exit_alpha0"],
            exit_gain=1.0 if morph is None else morph["exit_gain"],
        )
        self._transition = run
        # 预演帧：先向插件要第 0 帧，吸回时绑定到达场与落位亮度，再画出第一帧。
        setup_started = time.perf_counter()
        first = self._transition_first_points(run)
        if first is not None and reveal is not None:
            try:
                if not exiting:
                    self._bind_transition_reveal(run, first)
                if morph is not None and morph["glide"]:
                    run.morph_active = bool(reveal.set_morph(
                        morph["outgoing"], morph["incoming"], window=morph["window"],
                        outgoing_level_info=morph["outgoing_level_info"],
                        incoming_level_info=morph["incoming_level_info"],
                        cmap=morph["cmap"],
                    ))
            except Exception as exc:
                self._failed[record.plugin_id] = f"过渡逐体素揭示失败：{type(exc).__name__}: {exc}"
                self._finish_volume_transition(completed=False)
                first = None
        if first is not None:
            self._install_transition_observer(run)
            self._start_transition_timer()
            try:
                self._tick_volume_transition(first)
            except Exception as exc:
                print(f"Volume transition first frame failed: {exc}")
        if self._transition is not run:
            return False
        run.preroll_ms = (time.perf_counter() - setup_started) * 1000.0
        run.started_at = time.perf_counter()
        return True

    def _resolve_auto_transition(self, other, current):
        """按两页的体素差集决定过渡方向；差异无法计算时返回 None。"""
        try:
            from bandscope.core.crop_model import diff_samples_masks
        except Exception:
            return None
        diff = diff_samples_masks(other, current)
        if diff is None:
            print(
                "Volume transition skipped: the page diff could not be computed"
                " (other: full_shape=%s data_bounds=%s shape=%s;"
                " current: full_shape=%s data_bounds=%s shape=%s)"
                % (
                    other.get("full_shape") if isinstance(other, dict) else None,
                    other.get("data_bounds") if isinstance(other, dict) else None,
                    tuple(np.asarray(other["data"]).shape) if isinstance(other, dict) else None,
                    current.get("full_shape"),
                    current.get("data_bounds"),
                    tuple(np.asarray(current["data"]).shape),
                )
            )
            return None
        if diff["has_removed"] and diff["has_added"]:
            return TRANSITION_KIND_BOTH
        if diff["has_removed"]:
            return TRANSITION_KIND_EXIT
        if diff["has_added"]:
            return TRANSITION_KIND_ENTER
        print("Volume transition skipped: no voxel differs between the two pages")
        return None

    def _begin_both_transition(self, record, surfaces, plotter, volume_session,
                               current, other, outgoing) -> bool:
        """双向过渡：退场粒子画在上页网格、吸回粒子点亮新页网格，同一时钟驱动。

        粒子预算按两侧有效体素数分摊，总量取两个方向声明点数的较大值（不超过单次
        上限）；总时长取两个方向时长的较大值。插件只收到既有的 exit / enter 两套
        回调，``_exit`` 与 ``_enter`` 状态槽天然并存。
        """
        from bandscope.core.crop_model import diff_samples_masks, minimal_spatial_bounds

        diff = diff_samples_masks(other, current)
        if diff is None or not (diff["has_removed"] and diff["has_added"]):
            return False
        try:
            counts = {
                direction: int(record.instance.volume_transition_point_count(direction))
                for direction in TRANSITION_KINDS
            }
            durations = {
                direction: float(record.instance.volume_transition_duration(direction))
                for direction in TRANSITION_KINDS
            }
        except Exception as exc:
            self._failed[record.plugin_id] = (
                f"过渡参数读取失败：{type(exc).__name__}: {exc}"
            )
            return False
        for direction in TRANSITION_KINDS:
            if counts[direction] <= 0 or durations[direction] <= 0.0:
                # 只有一个方向能播：退回单向，不假装双向。
                fallback = (
                    TRANSITION_KIND_EXIT
                    if counts[TRANSITION_KIND_EXIT] > 0
                    and durations[TRANSITION_KIND_EXIT] > 0.0
                    else TRANSITION_KIND_ENTER
                )
                if counts[fallback] <= 0 or durations[fallback] <= 0.0:
                    return False
                return self.begin_volume_transition(fallback, other, outgoing=outgoing)
            counts[direction] = max(
                MIN_INTRO_POINTS, min(MAX_INTRO_POINTS, counts[direction])
            )
            durations[direction] = max(
                MIN_INTRO_DURATION, min(MAX_INTRO_DURATION, durations[direction])
            )
        level_info = getattr(volume_session, "level_info", None)
        world_frame = getattr(volume_session, "world_frame", None)
        if not level_info or world_frame is None:
            return False
        try:
            old_data = np.asarray(other["data"])
            new_data = np.asarray(current["data"])
            old_bounds = minimal_spatial_bounds(other)
            new_bounds = minimal_spatial_bounds(current)
            origin_new, spacing = world_frame()
        except Exception as exc:
            self._failed[record.plugin_id] = (
                f"过渡目标抽样失败：{type(exc).__name__}: {exc}"
            )
            return False
        removed = np.asarray(diff["removed_in_old"], dtype=bool)
        added = np.asarray(diff["added_in_new"], dtype=bool)
        if removed.shape != old_data.shape or added.shape != new_data.shape:
            return False
        removed_total = int(np.count_nonzero(np.isfinite(old_data) & removed))
        added_total = int(np.count_nonzero(np.isfinite(new_data) & added))
        if removed_total <= 0 or added_total <= 0:
            return False
        total = max(counts[TRANSITION_KIND_EXIT], counts[TRANSITION_KIND_ENTER])
        share = removed_total / float(removed_total + added_total)
        exit_count = int(round(total * share))
        exit_count = max(1, min(total - 1, exit_count)) if total > 1 else 1
        enter_count = max(1, total - exit_count)
        start = tuple(
            int(new_bounds[2 * axis]) - int(old_bounds[2 * axis]) for axis in range(3)
        )
        origin_old = shifted_origin(origin_new, start, spacing)
        try:
            flat_exit, weights_exit = sample_intro_targets(
                old_data, level_info, count=exit_count,
                seed=INTRO_SAMPLE_SEED + 1, restrict=removed,
            )
            flat_enter, weights_enter = sample_intro_targets(
                new_data, level_info, count=enter_count,
                seed=INTRO_SAMPLE_SEED + 2, restrict=added,
            )
        except Exception as exc:
            self._failed[record.plugin_id] = (
                f"过渡目标抽样失败：{type(exc).__name__}: {exc}"
            )
            return False
        if flat_exit.size == 0 or flat_enter.size == 0:
            fallback = (
                TRANSITION_KIND_EXIT if flat_exit.size else TRANSITION_KIND_ENTER
            )
            return self.begin_volume_transition(fallback, other, outgoing=outgoing)
        targets_exit = intro_world_positions(
            flat_exit, old_data.shape, origin=origin_old, spacing=spacing
        )
        targets_enter = intro_world_positions(
            flat_enter, new_data.shape, origin=origin_new, spacing=spacing
        )
        morph = self._prepare_transition_morph(
            TRANSITION_KIND_EXIT, other, outgoing, volume_session, current,
            other, current, removed, flat_exit, old_data, old_bounds, new_bounds, spacing,
        )
        spec = self._intro_page_spec()
        full_shape = tuple(
            int(size) for size in (other.get("full_shape") or old_data.shape)[:3]
        )
        spacing_tuple = tuple(float(value) for value in spacing)
        page_id = str(getattr(spec, "page_id", "") or "")
        page_title = str(getattr(spec, "title", "") or "")
        exit_source = VolumeIntroSource(
            plugin_id=record.plugin_id,
            source_token=uuid.uuid4().hex,
            page_id=page_id,
            page_title=page_title,
            full_shape=full_shape,
            data_bounds=tuple(int(value) for value in old_bounds),
            shape=tuple(int(size) for size in old_data.shape),
            spacing=spacing_tuple,
            origin=tuple(float(value) for value in origin_old),
            targets=read_only_array(targets_exit, dtype=np.float32),
            weights=read_only_array(weights_exit, dtype=np.float32),
            max_points=MAX_INTRO_POINTS,
            kind=TRANSITION_KIND_EXIT,
        )
        enter_source = VolumeIntroSource(
            plugin_id=record.plugin_id,
            source_token=uuid.uuid4().hex,
            page_id=page_id,
            page_title=page_title,
            full_shape=full_shape,
            data_bounds=tuple(int(value) for value in new_bounds),
            shape=tuple(int(size) for size in new_data.shape),
            spacing=spacing_tuple,
            origin=tuple(float(value) for value in origin_new),
            targets=read_only_array(targets_enter, dtype=np.float32),
            weights=read_only_array(weights_enter, dtype=np.float32),
            max_points=MAX_INTRO_POINTS,
            kind=TRANSITION_KIND_ENTER,
        )
        overlay = self._ensure_intro_overlay(spacing, surfaces=surfaces, plotter=plotter)
        if overlay is None:
            return False
        cmap = self._intro_colormap()
        try:
            record.instance.on_volume_transition_started(exit_source)
        except Exception as exc:
            self._failed[record.plugin_id] = (
                f"过渡准备失败：{type(exc).__name__}: {exc}"
            )
            return False
        try:
            record.instance.on_volume_transition_started(enter_source)
        except Exception as exc:
            self._failed[record.plugin_id] = (
                f"过渡准备失败：{type(exc).__name__}: {exc}"
            )
            try:
                record.instance.on_volume_transition_finished(
                    exit_source, completed=False
                )
            except Exception:
                pass
            return False
        hidden = np.ascontiguousarray(added.ravel(order="F"))
        target_voxel_index = vtk_flat_indices(flat_enter, new_data.shape)
        started = self._begin_transition_reveal(volume_session, hidden)
        if started is None:
            for source in (exit_source, enter_source):
                try:
                    record.instance.on_volume_transition_finished(
                        source, completed=False
                    )
                except Exception:
                    pass
            return False
        reveal, baseline = started
        run = _TransitionRun(
            plugin_id=record.plugin_id,
            instance=record.instance,
            source=enter_source,
            kind=TRANSITION_KIND_BOTH,
            duration=max(
                durations[TRANSITION_KIND_EXIT], durations[TRANSITION_KIND_ENTER]
            ),
            enter_duration=durations[TRANSITION_KIND_ENTER],
            started_at=None,
            scene_token=self._intro_scene_token(volume_session),
            view_id=getattr(surfaces, "view_id", None) if surfaces is not None else None,
            plotter=plotter,
            volume_session=volume_session,
            overlay=overlay,
            cmap=cmap,
            reveal=reveal,
            baseline=baseline,
            target_voxel_index=target_voxel_index,
            hidden=hidden,
            glide_window=TRANSITION_GLIDE_WINDOW[TRANSITION_KIND_EXIT],
            exit_leg=_ExitLeg(
                source=exit_source,
                duration=durations[TRANSITION_KIND_EXIT],
                overlay=overlay,
                name=TRANSITION_EXIT_OVERLAY,
                particle_out=None if morph is None else morph["particle_out"],
                alpha0=None if morph is None else morph["exit_alpha0"],
                gain=1.0 if morph is None else morph["exit_gain"],
            ),
        )
        self._transition = run
        setup_started = time.perf_counter()
        first = self._transition_first_points(run)
        if first is not None and reveal is not None:
            try:
                self._bind_transition_reveal(run, first[1])
                if morph is not None:
                    run.morph_active = bool(reveal.set_morph(
                        morph["outgoing"], morph["incoming"], window=morph["window"],
                        outgoing_level_info=morph["outgoing_level_info"],
                        incoming_level_info=morph["incoming_level_info"],
                        cmap=morph["cmap"],
                    ))
            except Exception as exc:
                self._failed[record.plugin_id] = (
                    f"过渡逐体素揭示失败：{type(exc).__name__}: {exc}"
                )
                self._finish_volume_transition(completed=False)
                first = None
        if first is not None:
            self._install_transition_observer(run)
            self._start_transition_timer()
            try:
                self._tick_volume_transition(first)
            except Exception as exc:
                print(f"Volume transition first frame failed: {exc}")
        if self._transition is not run:
            return False
        run.preroll_ms = (time.perf_counter() - setup_started) * 1000.0
        run.started_at = time.perf_counter()
        return True

    def cancel_volume_transition(self) -> None:
        """立即结束过渡（如果正在播放），并恢复真实体素的可见性。"""
        if self._transition is not None:
            self._finish_volume_transition(completed=False)

    def cancel_for_surfaces(self, surfaces) -> None:
        """取消绑定到这一套渲染面（plotter / volume_session）的入场与过渡。

        失焦、换主、销毁与换页都走这里：只结束属于这一套画布的动画，另一侧视图
        正在播放的动画不受影响。
        """
        if surfaces is None:
            return
        plotter = getattr(surfaces, "plotter", None)
        volume_session = getattr(surfaces, "volume_session", None)

        def bound(run) -> bool:
            if run is None:
                return False
            if plotter is not None and getattr(run, "plotter", None) is plotter:
                return True
            return (
                volume_session is not None
                and getattr(run, "volume_session", None) is volume_session
            )

        if bound(self._intro):
            self._finish_volume_intro(completed=False)
        if bound(self._transition):
            self._finish_volume_transition(completed=False)
        # 双视图迁移的两端都算「这一套渲染面」：任一端失焦 / 销毁都成对收尾。
        self._cancel_migration_for(plotter, volume_session)
        if plotter is not None:
            entry = self._plotter_overlays.get(id(plotter))
            if entry is not None and entry[0] is plotter:
                self._plotter_overlays.pop(id(plotter), None)
        overlay = getattr(surfaces, "intro_overlay", None)
        if (
            overlay is not None
            and overlay is not self._intro_overlay
            and getattr(overlay, "active", False)
        ):
            try:
                overlay.clear(render=False)
            except Exception:
                pass

    def cancel_all_overlays(self) -> None:
        """关停 / 换源：结束所有动画并清掉每一套渲染面上的叠加层。"""
        self.cancel_volume_intro()
        self.cancel_volume_transition()
        self.cancel_volume_migration()
        surfaces_list = []
        target = self._target_surfaces()
        if target is not None:
            surfaces_list.append(target)
        # 部分测试替身是未构造 QWidget 的裸 __new__ 实例：未知属性会触发 sip
        # RuntimeError，只从实例 __dict__ 取渲染面表。
        registry = getattr(self.window, "__dict__", {}).get("_view_surfaces")
        if isinstance(registry, dict):
            surfaces_list.extend(list(registry.values()))
        for surfaces in surfaces_list:
            overlay = getattr(surfaces, "intro_overlay", None)
            if overlay is None:
                continue
            try:
                overlay.clear(render=False)
            except Exception:
                pass
            try:
                surfaces.intro_overlay = None
            except Exception:
                pass
        for _owner, overlay in list(self._plotter_overlays.values()):
            try:
                overlay.clear(render=False)
            except Exception:
                pass
        self._plotter_overlays.clear()

    def _prepare_transition_morph(self, kind, other, outgoing, volume_session, current,
                                  full_ctx, reduced_ctx, mask, flat, full_data,
                                  full_bounds, current_bounds, spacing):
        """把上一页的显示数组搬到当前网格，并判断两页的显示映射是否不同。

        返回 None（不启用）或一个字典：``outgoing`` / ``incoming``（当前网格上的
        ``(N, 2)`` 显示数组）、``glide``（可见体素上的两份数组是否不同）、``window``、
        两侧 ``level_info``、色带名、``hidden_local``（当前网格上被去掉的体素）、
        ``particle_out``（目标体素在上一页数组上的颜色坐标与 alpha）与退场第 0 帧的
        粒子不透明度 ``exit_alpha0``。任何一步对不上都只让滑移不启用。
        """
        from bandscope.core.crop_model import minimal_spatial_bounds

        def skip(reason):
            """滑移不启用时只记一行日志：过渡照常按原有路径播放。"""
            print("Volume transition glide skipped: " + str(reason))
            return None

        if not isinstance(outgoing, dict) or outgoing.get("display") is None:
            return skip("no outgoing display snapshot")
        exiting = kind == TRANSITION_KIND_EXIT
        arrays = np.asarray(outgoing.get("display"))
        try:
            out_shape = tuple(int(size) for size in outgoing.get("shape") or ())
            out_bounds = tuple(int(value) for value in outgoing.get("data_bounds") or ())
            out_full = tuple(int(size) for size in outgoing.get("full_shape") or out_shape)
        except (TypeError, ValueError):
            return skip("snapshot geometry is not parsable")
        if len(out_shape) != 3 or len(out_bounds) != 6 or arrays.ndim != 2 or arrays.shape[1] != 2:
            return skip("snapshot shape %s / bounds %s are not a (N, 2) grid" % (out_shape, out_bounds))
        if arrays.shape[0] != out_shape[0] * out_shape[1] * out_shape[2]:
            return skip("snapshot length does not match its shape")
        # 快照必须与载荷同源，且描述的正是「另一侧」那一页的网格。
        other_page = str(other.get("page_id", "")) if isinstance(other, dict) else ""
        snapshot_page = str(outgoing.get("page_id", ""))
        if other_page and snapshot_page and other_page != snapshot_page:
            return skip("snapshot page %s does not match payload page %s" % (snapshot_page, other_page))
        full_shape = tuple(int(size) for size in (full_ctx.get("full_shape") or full_data.shape)[:3])
        if out_full != full_shape:
            return skip("snapshot full shape %s does not match %s" % (out_full, full_shape))
        side_bounds = full_bounds if exiting else minimal_spatial_bounds(reduced_ctx)
        side_data = full_data if exiting else np.asarray(reduced_ctx["data"])
        if out_bounds != tuple(int(value) for value in side_bounds):
            return skip("snapshot bounds %s do not match %s" % (out_bounds, tuple(side_bounds)))
        if out_shape != tuple(int(size) for size in side_data.shape):
            return skip("snapshot shape %s does not match %s" % (out_shape, tuple(side_data.shape)))
        size = int(np.asarray(volume_session.level_data).size)
        if size <= 0 or size > TRANSITION_MORPH_MAX_VOXELS:
            return skip("the volume is too large for the display glide")
        current_shape = tuple(int(size) for size in np.asarray(current["data"]).shape)
        try:
            out_grid = reindex_display_arrays(
                arrays, out_shape, out_bounds, current_shape, current_bounds
            )
            incoming = volume_session.export_display_arrays()
        except Exception as exc:
            print(f"Volume transition glide unavailable: {exc}")
            return None
        if incoming is None or np.asarray(incoming).shape[0] != size:
            return skip("the session has no display arrays for the new page")
        incoming = np.ascontiguousarray(incoming, dtype=np.float32).reshape(-1, 2)
        if exiting:
            restricted = _mask_on_grid(mask, full_bounds, current_bounds, current_shape)
            if restricted is None:
                return skip("the removed-voxel mask does not fit the new page grid")
            hidden_local = np.ascontiguousarray(restricted.ravel(order="F"))
            # 被去掉的体素交给粒子代表：不在新页网格里原地淡出。
            out_grid[hidden_local] = 0.0
        else:
            hidden_local = np.ascontiguousarray(mask.ravel(order="F"))
        keep = np.ones(size, dtype=bool)
        keep[hidden_local] = False
        glide = not np.array_equal(out_grid[keep], incoming[keep])
        particle_out = None
        exit_alpha0 = None
        exit_gain = 1.0
        if exiting:
            index = vtk_flat_indices(flat, full_data.shape)
            if index.size and int(index.max()) < arrays.shape[0]:
                particle_out = np.ascontiguousarray(arrays[index], dtype=np.float32)
                exit_alpha0, exit_gain = self._transition_exit_alpha(
                    volume_session, np.asarray(arrays[:, 1], dtype=np.float32),
                    np.asarray(mask, dtype=bool).ravel(order="F"), particle_out[:, 1], spacing,
                )
        return {
            "outgoing": out_grid,
            "incoming": incoming,
            "glide": bool(glide),
            "window": TRANSITION_GLIDE_WINDOW[kind],
            "hidden_local": hidden_local,
            "outgoing_level_info": dict(outgoing.get("level_info") or {}),
            "incoming_level_info": dict(getattr(volume_session, "level_info", None) or {}),
            "cmap": outgoing.get("cmap") or self._intro_colormap(),
            "particle_out": particle_out,
            "exit_alpha0": exit_alpha0,
            "exit_gain": exit_gain,
        }

    def _transition_exit_alpha(self, volume_session, out_alpha, removed_mask, target_alpha, spacing):
        """退场第 0 帧每个粒子的不透明度：按被去掉体素在上一页的等效不透明度校准。

        与吸回方向的落位校准同一套做法：粒子数远少于被去掉的体素，用「被去掉体素的
        等效不透明度之和 ÷ 目标体素之和」做增益（封顶），稀疏的粒子云在第 0 帧的总
        亮度才与被去掉的区域一致，不会突然亮成一片不透明方块。
        """
        volume = getattr(volume_session, "volume", None)
        unit = 0.0
        try:
            unit = float(volume.GetProperty().GetScalarOpacityUnitDistance())
        except Exception:
            unit = 0.0
        thickness = float(np.mean(np.asarray(spacing, dtype=np.float64)))
        targets = _intro_equivalent_opacity(target_alpha, thickness, unit)
        visible = _intro_equivalent_opacity(
            out_alpha[removed_mask & (out_alpha > INTRO_REVEAL_VISIBLE_THRESHOLD)],
            thickness, unit,
        )
        gain = 1.0
        total_targets = float(targets.sum())
        total_visible = float(visible.sum())
        if total_targets > 0.0 and total_visible > total_targets:
            gain = min(INTRO_LANDING_GAIN_MAX, total_visible / total_targets)
        return np.clip(gain * targets, 0.0, 1.0).astype(np.float32), float(gain)

    def _begin_transition_reveal(self, volume_session, hidden):
        """挂上带掩码的揭示通道（只有隐藏子集清零），返回 ``(通道, 基线不透明度)``。"""
        data = getattr(volume_session, "level_data", None)
        size = int(np.asarray(data).size) if data is not None else 0
        if size <= 0 or size > INTRO_REVEAL_MAX_VOXELS:
            print("Volume transition skipped: the volume is too large for the per-voxel reveal")
            return None
        reveal = None
        try:
            from bandscope.rendering.render_core import VolumeReveal

            reveal = VolumeReveal(volume_session, width=INTRO_REVEAL_WIDTH)
            baseline = reveal.begin(hidden=hidden)
        except Exception as exc:
            print(f"Volume transition reveal unavailable: {exc}")
            if reveal is not None:
                try:
                    reveal.finish()
                except Exception:
                    pass
            return None
        return reveal, baseline

    def _request_transition_points(self, run, source, progress: float):
        """向插件要某一帧点集并校验；拿不到时收尾本次过渡并返回 None。"""
        try:
            points = run.instance.volume_transition_frame(source, progress)
        except Exception as exc:
            self._failed[run.plugin_id] = f"过渡帧生成失败：{type(exc).__name__}: {exc}"
            self._finish_volume_transition(completed=False)
            return None
        if points is None:
            self._finish_volume_transition(completed=False)
            return None
        try:
            return validate_volume_intro_points(points, max_points=source.max_points)
        except VolumeIntroError as exc:
            self._failed[run.plugin_id] = f"过渡点集无效：{exc}"
            self._finish_volume_transition(completed=False)
            return None

    def _transition_first_points(self, run):
        """第 0 帧：双向过渡返回 ``(退场点集, 吸回点集)``，单向只返回一份。"""
        if run.exit_leg is not None:
            exit_points = self._request_transition_points(run, run.exit_leg.source, 0.0)
            if exit_points is None:
                return None
            enter_points = self._request_transition_points(run, run.source, 0.0)
            if enter_points is None:
                return None
            return exit_points, enter_points
        return self._request_transition_points(run, run.source, 0.0)

    def _bind_transition_reveal(self, run, points) -> None:
        """用第 0 帧的落位进度给隐藏子集定到达时间，并校准粒子落位亮度。"""
        source = run.source
        count = int(np.asarray(points.positions).shape[0])
        if count != source.point_count:
            raise VolumeIntroError(
                f"过渡第 0 帧有 {count} 个点，与目标体素数 {source.point_count} 不一致。"
            )
        baseline = run.baseline
        if baseline is None:
            raise VolumeIntroError("过渡揭示通道没有给出基线不透明度。")
        volume_session = run.volume_session
        origin_new, spacing = volume_session.world_frame()
        field = build_arrival_field(
            baseline,
            source.shape,
            origin=origin_new,
            spacing=spacing,
            targets=source.targets,
            landing=points.landing,
            width=INTRO_REVEAL_WIDTH,
            visible_threshold=INTRO_REVEAL_VISIBLE_THRESHOLD,
            distance_term=INTRO_REVEAL_DISTANCE_TERM,
            restrict=run.hidden,
        )
        run.reveal.bind(field.order, field.arrival, baseline)
        run.landing_alpha, run.landing_gain = self._intro_landing_alpha(run, baseline, field)
        run.baseline = None
        run.reveal_bound = True

    def _skip_transition_morph(self, run, progress: float) -> bool:
        """帧预算超限时隔帧更新滑移：粒子照常每帧画，整块插值隔一帧写一次。

        第 0 帧（预演帧）与进度 1 必须写：前者是起点画面，后者是终点画面。
        """
        if not run.morph_active or run.morph_stride <= 1 or run.started_at is None:
            return False
        if progress >= 1.0:
            return False
        run.morph_frames += 1
        return run.morph_frames % run.morph_stride != 0

    def _advance_transition_reveal(self, run, points, progress: float) -> bool:
        """把吸回的揭示推进到当前进度；第 0 帧先用插件给的落位进度绑定到达场。"""
        reveal = run.reveal
        try:
            # 退场没有到达场：揭示通道只承载映射滑移，不需要绑定。双向过渡的
            # 吸回腿与单向吸回同义，同样用落位进度绑定隐藏子集的到达时间。
            if not run.reveal_bound and run.kind in (
                TRANSITION_KIND_ENTER, TRANSITION_KIND_BOTH
            ):
                self._bind_transition_reveal(run, points)
            reveal.advance(progress)
        except Exception as exc:
            self._failed[run.plugin_id] = f"过渡逐体素揭示失败：{type(exc).__name__}: {exc}"
            return False
        return True

    def _transition_leg_rgba(self, run, points, progress, *, kind, cmap,
                             particle_out=None, alpha0=None, blend=1.0):
        """一条腿这一帧的 RGBA：退场从上一页外观滑到新页外观，吸回落位后淡出。"""
        level_info = getattr(run.volume_session, "level_info", None)
        if not level_info:
            raise VolumeIntroError("过渡缺少体渲染的色阶信息。")
        count = int(np.asarray(points.positions).shape[0])
        scalars = points.scalars if points.scalars is not None else np.ones(count, dtype=np.float32)
        scalars = np.asarray(scalars, dtype=np.float32)
        from bandscope.rendering.volume_intro import intro_rgba

        if (
            kind == TRANSITION_KIND_EXIT
            and particle_out is not None
            and particle_out.shape[0] == count
        ):
            # 退场粒子接替被去掉的体素：颜色从上一页的外观滑到新页的外观。
            # 吸回方向的新体素在上一页里并不存在，粒子直接用新页的外观。
            outgoing = particle_out[:, 0]
            scalars = outgoing + (scalars - outgoing) * np.float32(blend)
        rgba = intro_rgba(scalars, cmap, level_info)
        if kind == TRANSITION_KIND_ENTER:
            # 吸回与入场同义：粒子落位时降到体素的等效不透明度，落位后淡出。
            rgba[:, 3] *= self._intro_point_alpha(run, points, progress)
        else:
            if points.alpha is not None:
                rgba[:, 3] *= np.asarray(points.alpha, dtype=np.float32)
            else:
                rgba[:, 3] *= np.float32(points.opacity)
            if alpha0 is not None and alpha0.shape[0] == count:
                rgba[:, 3] *= alpha0
        return rgba

    def _present_transition_points(self, run, overlay, points, rgba, *,
                                  name=None, total=None, track_slow=True) -> bool:
        """把这一帧还看得见的粒子画进指定命名槽；全部淡出后只撤这一槽。"""
        if overlay is None:
            return False
        alive = rgba[:, 3] > INTRO_OVERLAY_EPSILON
        if not bool(alive.any()):
            if getattr(overlay, "active", True):
                self._clear_overlay_slot(overlay, name, render=True)
            return True
        shape = "point" if run.force_points else points.shape
        declared = int(run.source.point_count if total is None else total)
        started = time.perf_counter()
        try:
            from bandscope.rendering.volume_intro import MAX_CUBE_POINTS

            kwargs = dict(
                opacity=1.0,
                size=float(points.size),
                shape=shape,
                render=True,
                total=declared,
            )
            if name is None:
                overlay.show(points.positions[alive], rgba[alive], **kwargs)
            else:
                try:
                    overlay.show(
                        points.positions[alive], rgba[alive], name=name, **kwargs
                    )
                except TypeError:
                    # 只支持单槽的旧替身：退回默认槽，粒子仍然会画出来。
                    overlay.show(points.positions[alive], rgba[alive], **kwargs)
        except Exception as exc:
            self._failed[run.plugin_id] = f"过渡绘制失败：{exc}"
            return False
        elapsed = time.perf_counter() - started
        if (
            track_slow
            and shape != "point"
            and declared <= MAX_CUBE_POINTS
            and run.started_at is not None
        ):
            run.slow_frames = run.slow_frames + 1 if elapsed > INTRO_SLOW_FRAME_SECONDS else 0
            if run.slow_frames >= INTRO_SLOW_FRAME_LIMIT:
                run.force_points = True
        return True

    def _clear_overlay_slot(self, overlay, name, *, render: bool) -> None:
        """清掉一个命名槽；不支持 ``name`` 的旧叠加层退回整层清理。"""
        if overlay is None:
            return
        try:
            overlay.clear(render=render, name=name)
        except TypeError:
            try:
                overlay.clear(render=render)
            except Exception:
                pass
        except Exception:
            pass

    def _draw_transition_points(self, run, points, progress: float) -> bool:
        """单向过渡：把这一帧还看得见的粒子画进场景。"""
        blend = float(glide_factor(progress, run.glide_window)) if run.morph_active else 1.0
        try:
            rgba = self._transition_leg_rgba(
                run, points, progress,
                kind=run.kind,
                cmap=self._intro_colormap(run),
                particle_out=run.particle_out if run.morph_active else None,
                alpha0=run.exit_alpha0,
                blend=blend,
            )
        except Exception as exc:
            self._failed[run.plugin_id] = f"过渡配色失败：{type(exc).__name__}: {exc}"
            return False
        return self._present_transition_points(run, run.overlay, points, rgba)

    def _draw_both_points(self, run, exit_points, enter_points,
                          exit_progress: float, enter_progress: float) -> bool:
        """双向过渡：退场腿画在第二槽、吸回腿画在默认槽，互不覆盖。"""
        leg = run.exit_leg
        if leg is not None and not leg.done and exit_points is not None:
            blend = float(glide_factor(exit_progress, run.glide_window)) if run.morph_active else 1.0
            try:
                rgba = self._transition_leg_rgba(
                    run, exit_points, exit_progress,
                    kind=TRANSITION_KIND_EXIT,
                    cmap=self._intro_colormap(run),
                    particle_out=leg.particle_out if run.morph_active else None,
                    alpha0=leg.alpha0,
                    blend=blend,
                )
            except Exception as exc:
                self._failed[run.plugin_id] = (
                    f"过渡配色失败：{type(exc).__name__}: {exc}"
                )
                return False
            if not self._present_transition_points(
                run, leg.overlay, exit_points, rgba,
                name=leg.name, total=int(leg.source.point_count), track_slow=False,
            ):
                return False
        if not run.enter_done and enter_points is not None:
            try:
                rgba = self._transition_leg_rgba(
                    run, enter_points, enter_progress,
                    kind=TRANSITION_KIND_ENTER,
                    cmap=self._intro_colormap(run),
                )
            except Exception as exc:
                self._failed[run.plugin_id] = (
                    f"过渡配色失败：{type(exc).__name__}: {exc}"
                )
                return False
            if not self._present_transition_points(
                run, run.overlay, enter_points, rgba,
                name=TRANSITION_PRIMARY_OVERLAY,
                total=int(run.source.point_count),
            ):
                return False
        return True

    def _complete_exit_leg(self, run) -> None:
        """退场腿先到进度 1：清掉它的第二槽，吸回腿继续走完。"""
        leg = run.exit_leg
        if leg is None or leg.done:
            return
        leg.done = True
        self._clear_overlay_slot(leg.overlay, leg.name, render=True)

    def _start_transition_timer(self) -> None:
        timer = self._transition_timer
        if timer is None:
            timer = QTimer()
            timer.setInterval(INTRO_FRAME_INTERVAL_MS)
            timer.timeout.connect(self._tick_volume_transition)
            self._transition_timer = timer
        timer.start()

    def _stop_transition_timer(self) -> None:
        timer = self._transition_timer
        if timer is not None:
            timer.stop()

    def _install_transition_observer(self, run) -> None:
        """用户在三维视图里一交互就跳过过渡：视角操作不该被动画挡住。"""
        iren = getattr(getattr(run, "plotter", None), "iren", None)
        if iren is None:
            return
        try:
            run.observer_tag = iren.add_observer(
                "StartInteractionEvent", self._on_transition_interaction
            )
        except Exception:
            run.observer_tag = None

    def _remove_transition_observer(self, run) -> None:
        tag = run.observer_tag
        run.observer_tag = None
        if tag is None:
            return
        iren = getattr(getattr(run, "plotter", None), "iren", None)
        if iren is None:
            return
        for name in ("remove_observer", "RemoveObserver"):
            remover = getattr(iren, name, None)
            if remover is None:
                continue
            try:
                remover(tag)
                break
            except Exception:
                continue

    def _on_transition_interaction(self, *_args) -> None:
        self.cancel_volume_transition()

    def _tick_volume_transition(self, points=None) -> None:
        """一帧：按真实流逝时间算进度，向插件要点集，校验后点亮体素并画粒子。

        双向过渡用同一个定时器同步驱动两条腿：各自按自己的时长算进度，任一腿先到
        进度 1 只清掉该侧叠加层，两条腿都完成才统一收尾。
        """
        run = self._transition
        if run is None:
            self._stop_transition_timer()
            return
        volume_session = run.volume_session
        if (
            volume_session is None
            or not getattr(volume_session, "active", False)
            or self._intro_scene_token(volume_session) != run.scene_token
        ):
            self._finish_volume_transition(completed=False)
            return
        started = time.perf_counter()
        preroll = run.started_at is None
        if preroll:
            enter_progress = exit_progress = 0.0
        else:
            elapsed = max(0.0, started - run.started_at)
            if run.exit_leg is None:
                enter_progress = min(1.0, elapsed / run.duration)
                exit_progress = enter_progress
            else:
                enter_duration = (
                    run.enter_duration if run.enter_duration > 0.0 else run.duration
                )
                enter_progress = min(1.0, elapsed / enter_duration)
                exit_progress = min(
                    1.0, elapsed / max(run.exit_leg.duration, 1e-9)
                )
        if run.exit_leg is not None:
            exit_points = enter_points = None
            if points is not None:
                try:
                    exit_points, enter_points = points
                except (TypeError, ValueError):
                    exit_points = enter_points = None
            if exit_points is None and not run.exit_leg.done:
                exit_points = self._request_transition_points(
                    run, run.exit_leg.source, exit_progress
                )
                if exit_points is None:
                    return
            if enter_points is None and not run.enter_done:
                enter_points = self._request_transition_points(
                    run, run.source, enter_progress
                )
                if enter_points is None:
                    return
            if (
                run.reveal is not None
                and not run.enter_done
                and not self._skip_transition_morph(run, enter_progress)
            ):
                if not self._advance_transition_reveal(
                    run, enter_points, enter_progress
                ):
                    self._finish_volume_transition(completed=False)
                    return
            if not self._draw_both_points(
                run, exit_points, enter_points, exit_progress, enter_progress
            ):
                self._finish_volume_transition(completed=False)
                return
            if exit_progress >= 1.0:
                self._complete_exit_leg(run)
            if enter_progress >= 1.0:
                run.enter_done = True
            done = bool(run.enter_done and run.exit_leg.done)
            progress = enter_progress
        else:
            progress = enter_progress
            if points is None:
                points = self._request_transition_points(run, run.source, progress)
                if points is None:
                    return
            if run.reveal is not None and not self._skip_transition_morph(run, progress):
                if not self._advance_transition_reveal(run, points, progress):
                    self._finish_volume_transition(completed=False)
                    return
            if not self._draw_transition_points(run, points, progress):
                self._finish_volume_transition(completed=False)
                return
            done = progress >= 1.0
        if not preroll:
            if run.frame_ms is None:
                run.frame_ms = []
            run.frame_ms.append((time.perf_counter() - started) * 1000.0)
            if len(run.frame_ms) > INTRO_FRAME_LOG_LIMIT:
                del run.frame_ms[: -INTRO_FRAME_LOG_LIMIT]
            if run.morph_active and run.morph_stride == 1 and len(run.frame_ms) >= 5:
                budget = TRANSITION_MORPH_BUDGET_MS[1 if run.source.point_count > 60000 else 0]
                # 按最近几帧里最慢的一帧判定：只要有一帧超预算就把整块插值隔帧写。
                if float(max(run.frame_ms[-5:])) > budget:
                    run.morph_stride = 2
                    print("Volume transition glide: updating every other frame (frame budget exceeded)")
        if done:
            self._finish_volume_transition(completed=True)

    def _finish_volume_transition(self, *, completed: bool) -> None:
        """收尾：停表、撤监听、摘揭示通道、清两条腿的叠加层、恢复可见性并通知插件。

        双向过渡对两侧来源各通知一次，让插件的 ``_exit`` 与 ``_enter`` 状态槽都释放；
        单向过渡仍然只通知一次。叠加层按命名槽清理，先完成的一侧不会留下残影。
        """
        run = self._transition
        if run is None:
            return
        self._transition = None
        self._stop_transition_timer()
        self._remove_transition_observer(run)
        if run.reveal is not None:
            self._finish_intro_reveal(run)
        overlay = run.overlay
        run.overlay = None
        if overlay is not None and getattr(overlay, "active", True):
            try:
                overlay.clear(render=True)
            except Exception:
                pass
        leg = run.exit_leg
        if leg is not None:
            leg.done = True
            if leg.overlay is not None and leg.overlay is not overlay:
                self._clear_overlay_slot(leg.overlay, leg.name, render=True)
        self._set_volume_visible(True, volume_session=run.volume_session)
        sources = [run.source] if leg is None else [leg.source, run.source]
        for source in sources:
            try:
                run.instance.on_volume_transition_finished(
                    source, completed=completed
                )
            except Exception as exc:
                self._failed[run.plugin_id] = (
                    f"过渡收尾失败：{type(exc).__name__}: {exc}"
                )

    def transition_reveal_stats(self) -> Optional[dict]:
        """当前过渡的逐体素揭示状态（验收脚本读取）；没有在播放时返回 None。"""
        run = self._transition
        if run is None:
            return None
        reveal = run.reveal
        frame_ms = run.frame_ms or []
        leg = run.exit_leg
        return {
            "kind": run.kind,
            "both": bool(leg is not None),
            "exit_done": bool(leg is not None and leg.done),
            "enter_done": bool(run.enter_done),
            "bound": bool(run.reveal_bound),
            "visible_voxels": 0 if reveal is None else int(reveal.visible_count),
            "revealed_fraction": 0.0 if reveal is None else float(reveal.revealed_fraction),
            "landing_gain": float(run.landing_gain),
            "morph_active": bool(run.morph_active),
            "morph_stride": int(run.morph_stride),
            "exit_gain": float(run.exit_gain),
            "frames": len(frame_ms),
            "frame_ms_max": float(max(frame_ms)) if frame_ms else 0.0,
            "frame_ms_median": float(np.median(frame_ms)) if frame_ms else 0.0,
            "preroll_ms": float(run.preroll_ms),
            "force_points": bool(run.force_points),
        }

    # ------------------------------------------------------------------
    # 能力 8：双视图定向迁移（API 5，volume_migration_overlay）
    # ------------------------------------------------------------------
    @staticmethod
    def is_migration_plugin(record) -> bool:
        """是否声明了双视图定向迁移能力。"""
        manifest = getattr(record, "manifest", None)
        capabilities = set(getattr(manifest, "capabilities", ()) or ())
        return set(MIGRATION_CAPABILITIES).issubset(capabilities)

    @property
    def migration_active(self) -> bool:
        """双视图定向迁移是否正在播放。"""
        return self._migration is not None

    def _migration_record(self, plugin_id: str = ""):
        """本次迁移的插件：指定了 ID 就必须是它，否则取第一个声明该能力的。"""
        if plugin_id:
            record = self.manager.record(str(plugin_id))
            if self.record_is_open(record) and self.is_migration_plugin(record):
                return record
            return None
        for record in self.manager.ready_plugins():
            if self.is_migration_plugin(record) and self.record_is_open(record):
                return record
        return None

    def migration_parameters(self) -> Optional[tuple]:
        """本次迁移的 ``(粒子数, 时长)``（已按宿主范围夹紧）；不参与时返回 None。

        时长复用插件的退场时长，但宿主再夹到 :data:`MIGRATION_MIN_DURATION` ~
        :data:`MIGRATION_MAX_DURATION`：太短看不清接力、太长会把两个视图锁在动画里。
        """
        record = self._migration_record()
        if record is None:
            return None
        try:
            count = int(record.instance.volume_migration_point_count())
            duration = float(record.instance.volume_migration_duration())
        except Exception:
            return None
        if count <= 0 or duration <= 0.0:
            return None
        count = max(MIN_INTRO_POINTS, min(MAX_INTRO_POINTS, count))
        duration = max(MIGRATION_MIN_DURATION, min(MIGRATION_MAX_DURATION, duration))
        return count, duration

    def can_play_volume_migration(self) -> bool:
        """是否有就绪的迁移插件愿意播放：主窗口据此决定要不要计算迁移几何。"""
        return self.migration_parameters() is not None

    def begin_volume_migration(self, geometry) -> bool:
        """两端成对播放一次「V1 流出 → V2 涌入」的定向迁移；返回是否真的开始。

        ``geometry`` 由主窗口一次性算好（见 ``My3DAnalyzer._maybe_start_volume_migration``）：
        同一批物理体素在两侧网格里的世界坐标 / 显示权重、在 V1 网格上的保留掩码，
        以及两侧相机基底下的流向与逃逸距离。这里只负责渲染接线、两侧揭示通道、
        单定时器帧循环与成对收尾；任何一步失败都还原两端并返回 False，调用方仍可
        回退到单视图过渡路径。
        """
        self.cancel_volume_intro()
        self.cancel_volume_transition()
        self.cancel_volume_migration()
        parameters = self.migration_parameters()
        if parameters is None:
            return False
        count, duration = parameters
        record = self._migration_record()
        if record is None:
            return False
        surfaces_out = geometry.get("surfaces_out")
        surfaces_in = geometry.get("surfaces_in")
        if surfaces_out is None or surfaces_in is None or surfaces_out is surfaces_in:
            return False
        plotter_out = getattr(surfaces_out, "plotter", None)
        plotter_in = getattr(surfaces_in, "plotter", None)
        if plotter_out is None or plotter_in is None or plotter_out is plotter_in:
            return False
        volume_out = getattr(surfaces_out, "volume_session", None)
        volume_in = getattr(surfaces_in, "volume_session", None)
        if not getattr(volume_out, "active", False) or not getattr(volume_in, "active", False):
            return False
        try:
            shape_out = tuple(int(size) for size in geometry["shape_out"])
            shape_in = tuple(int(size) for size in geometry["shape_in"])
            data_out = np.asarray(getattr(volume_out, "level_data", None))
            data_in = np.asarray(getattr(volume_in, "level_data", None))
            mask = np.asarray(geometry["retained_mask"], dtype=bool)
            targets_out = np.asarray(geometry["targets_out"], dtype=np.float32)
            targets_in = np.asarray(geometry["targets_in"], dtype=np.float32)
            weights_out = np.asarray(geometry["weights_out"], dtype=np.float32).reshape(-1)
            weights_in = np.asarray(geometry["weights_in"], dtype=np.float32).reshape(-1)
            flat_out = np.asarray(geometry["flat_out"], dtype=np.int64).reshape(-1)
            flat_in = np.asarray(geometry["flat_in"], dtype=np.int64).reshape(-1)
        except (KeyError, TypeError, ValueError):
            return False
        if data_out.shape != shape_out or data_in.shape != shape_in:
            return False
        if data_out.size <= 0 or data_in.size <= 0:
            return False
        if data_out.size > INTRO_REVEAL_MAX_VOXELS or data_in.size > INTRO_REVEAL_MAX_VOXELS:
            print("Volume migration skipped: a view is too large for the per-voxel reveal")
            return False
        if mask.shape != shape_out or not bool(mask.any()):
            return False
        total = int(targets_out.shape[0]) if targets_out.ndim == 2 else 0
        if (
            total <= 0
            or targets_out.shape[1] != 3
            or targets_in.shape != targets_out.shape
            or weights_out.size != total
            or weights_in.size != total
            or flat_out.size != total
            or flat_in.size != total
        ):
            return False
        level_out = getattr(volume_out, "level_info", None)
        level_in = getattr(volume_in, "level_info", None)
        if not level_out or not level_in:
            return False
        try:
            origin_out, spacing_out = volume_out.world_frame()
            origin_in, spacing_in = volume_in.world_frame()
        except Exception as exc:
            self._failed[record.plugin_id] = f"迁移场景坐标读取失败：{type(exc).__name__}: {exc}"
            return False
        try:
            direction_out = tuple(float(value) for value in geometry["direction_out"])
            direction_in = tuple(float(value) for value in geometry["direction_in"])
            distance_out = float(geometry["distance_out"])
            distance_in = float(geometry["distance_in"])
        except (KeyError, TypeError, ValueError):
            return False
        spec_out = geometry.get("spec_out")
        spec_in = geometry.get("spec_in")
        key_out = geometry.get("target_voxel_index_out")
        key_in = geometry.get("target_voxel_index_in")
        try:
            if key_out is None:
                key_out = vtk_flat_indices(flat_out, shape_out)
            if key_in is None:
                key_in = vtk_flat_indices(flat_in, shape_in)
            key_out = np.ascontiguousarray(np.asarray(key_out, dtype=np.int64).reshape(-1))
            key_in = np.ascontiguousarray(np.asarray(key_in, dtype=np.int64).reshape(-1))
        except Exception:
            return False
        if key_out.size != total or key_in.size != total:
            return False
        spacing_tuple = tuple(float(value) for value in spacing_out)
        source_out = VolumeIntroSource(
            plugin_id=record.plugin_id,
            source_token=uuid.uuid4().hex,
            page_id=str(getattr(spec_out, "page_id", "") or ""),
            page_title=str(getattr(spec_out, "title", "") or ""),
            full_shape=tuple(int(size) for size in (geometry.get("full_shape_out") or shape_out)[:3]),
            data_bounds=tuple(int(value) for value in (geometry.get("data_bounds_out") or (0, 0, 0, 0, 0, 0))),
            shape=tuple(int(size) for size in shape_out),
            spacing=tuple(float(value) for value in spacing_out),
            origin=tuple(float(value) for value in origin_out),
            targets=read_only_array(targets_out, dtype=np.float32),
            weights=read_only_array(weights_out, dtype=np.float32),
            max_points=MAX_INTRO_POINTS,
            kind=TRANSITION_KIND_MIGRATE_OUT,
            flow_direction=direction_out,
            flow_distance=distance_out,
            flow_phase=MIGRATION_OUT_PHASE,
        )
        source_in = VolumeIntroSource(
            plugin_id=record.plugin_id,
            source_token=uuid.uuid4().hex,
            page_id=str(getattr(spec_in, "page_id", "") or ""),
            page_title=str(getattr(spec_in, "title", "") or ""),
            full_shape=tuple(int(size) for size in (geometry.get("full_shape_in") or shape_in)[:3]),
            data_bounds=tuple(int(value) for value in (geometry.get("data_bounds_in") or (0, 0, 0, 0, 0, 0))),
            shape=tuple(int(size) for size in shape_in),
            spacing=tuple(float(value) for value in spacing_in),
            origin=tuple(float(value) for value in origin_in),
            targets=read_only_array(targets_in, dtype=np.float32),
            weights=read_only_array(weights_in, dtype=np.float32),
            max_points=MAX_INTRO_POINTS,
            kind=TRANSITION_KIND_MIGRATE_IN,
            flow_direction=direction_in,
            flow_distance=distance_in,
            flow_phase=MIGRATION_IN_PHASE,
        )
        overlay_out = self._ensure_intro_overlay(spacing_out, surfaces=surfaces_out, plotter=plotter_out)
        overlay_in = self._ensure_intro_overlay(spacing_in, surfaces=surfaces_in, plotter=plotter_in)
        if overlay_out is None or overlay_in is None or overlay_out is overlay_in:
            print("Volume migration skipped: the two views do not have separate overlays")
            return False
        cmap_out = geometry.get("cmap_out") or self._intro_colormap()
        cmap_in = geometry.get("cmap_in") or self._intro_colormap()
        try:
            record.instance.on_volume_migration_started(source_out)
            record.instance.on_volume_migration_started(source_in)
        except Exception as exc:
            self._failed[record.plugin_id] = f"迁移准备失败：{type(exc).__name__}: {exc}"
            for source in (source_out, source_in):
                try:
                    record.instance.on_volume_migration_finished(source, completed=False)
                except Exception:
                    pass
            return False
        reveal_out = None
        reveal_in = None
        baseline_out = None
        baseline_in = None
        try:
            from bandscope.rendering.render_core import VolumeReveal

            retained = np.flatnonzero(mask.reshape(-1))
            hidden_out = vtk_flat_indices(retained, shape_out)
            reveal_out = VolumeReveal(volume_out, width=INTRO_REVEAL_WIDTH)
            baseline_out = reveal_out.begin(hidden=hidden_out)
            reveal_in = VolumeReveal(volume_in, width=INTRO_REVEAL_WIDTH)
            baseline_in = reveal_in.begin(hidden=None)
        except Exception as exc:
            print(f"Volume migration reveal unavailable: {exc}")
            for reveal in (reveal_out, reveal_in):
                if reveal is None:
                    continue
                try:
                    reveal.finish()
                except Exception:
                    pass
            for source in (source_out, source_in):
                try:
                    record.instance.on_volume_migration_finished(source, completed=False)
                except Exception:
                    pass
            return False
        try:
            regrow = build_regrow_arrival_field(
                baseline_out,
                shape_out,
                mask_c_order=mask,
                start_progress=MIGRATION_REGROW_WINDOW[0],
                end_progress=MIGRATION_REGROW_WINDOW[1],
                width=INTRO_REVEAL_WIDTH,
                fallback_direction=tuple(-float(value) for value in direction_out),
                origin=origin_out,
                spacing=spacing_out,
                visible_threshold=INTRO_REVEAL_VISIBLE_THRESHOLD,
            )
            reveal_out.bind(regrow.order, regrow.arrival, baseline_out)
        except Exception as exc:
            self._failed[record.plugin_id] = f"迁移长回到达场失败：{type(exc).__name__}: {exc}"
            for reveal in (reveal_out, reveal_in):
                try:
                    reveal.finish()
                except Exception:
                    pass
            for source in (source_out, source_in):
                try:
                    record.instance.on_volume_migration_finished(source, completed=False)
                except Exception:
                    pass
            return False
        try:
            out_alpha0, out_gain = self._transition_exit_alpha(
                volume_out,
                np.asarray(baseline_out, dtype=np.float32),
                np.ascontiguousarray(mask.ravel(order="F")),
                np.asarray(baseline_out, dtype=np.float32)[key_out],
                spacing_tuple,
            )
        except Exception:
            out_alpha0, out_gain = None, 1.0
        run = _MigrationRun(
            plugin_id=record.plugin_id,
            instance=record.instance,
            source_out=source_out,
            source_in=source_in,
            duration=duration,
            started_at=None,
            scene_token_out=self._intro_scene_token(volume_out),
            scene_token_in=self._intro_scene_token(volume_in),
            view_id_out=getattr(surfaces_out, "view_id", None),
            view_id_in=getattr(surfaces_in, "view_id", None),
            plotter_out=plotter_out,
            plotter_in=plotter_in,
            volume_out=volume_out,
            volume_in=volume_in,
            overlay_out=overlay_out,
            overlay_in=overlay_in,
            cmap_out=cmap_out,
            cmap_in=cmap_in,
            reveal_out=reveal_out,
            reveal_in=reveal_in,
            baseline_in=baseline_in,
            target_voxel_index_out=key_out,
            target_voxel_index_in=key_in,
            out_alpha0=out_alpha0,
            out_gain=float(out_gain),
            source=source_in,
            volume_session=volume_in,
        )
        self._migration = run
        setup_started = time.perf_counter()
        out_points = self._request_migration_points(run, source_out, 0.0)
        if out_points is None:
            return False
        in_points = self._request_migration_points(run, source_in, 0.0)
        if in_points is None:
            return False
        try:
            self._bind_migration_reveal(run, in_points, baseline_in)
        except Exception as exc:
            self._failed[record.plugin_id] = f"迁移逐体素揭示失败：{type(exc).__name__}: {exc}"
            self._finish_volume_migration(completed=False)
            return False
        self._install_migration_observers(run)
        self._start_migration_timer()
        try:
            self._tick_volume_migration((out_points, None))
        except Exception as exc:
            print(f"Volume migration first frame failed: {exc}")
        if self._migration is not run:
            return False
        run.preroll_ms = (time.perf_counter() - setup_started) * 1000.0
        run.started_at = time.perf_counter()
        return True

    def cancel_volume_migration(self) -> None:
        """立即成对结束迁移（如果正在播放），并恢复两端真实体素与叠加层。"""
        if self._migration is not None:
            self._finish_volume_migration(completed=False)

    def _cancel_migration_for(self, plotter, volume_session) -> None:
        """迁移绑定在给定画布 / 体渲染会话上时成对收尾（任一端命中即可）。"""
        run = self._migration
        if run is None:
            return
        if plotter is not None and (
            getattr(run, "plotter_out", None) is plotter
            or getattr(run, "plotter_in", None) is plotter
        ):
            self._finish_volume_migration(completed=False)
            return
        if volume_session is not None and (
            getattr(run, "volume_out", None) is volume_session
            or getattr(run, "volume_in", None) is volume_session
        ):
            self._finish_volume_migration(completed=False)

    def _request_migration_points(self, run, source, progress: float):
        """向插件要迁移某一端的一帧点集并校验；拿不到时成对收尾并返回 None。"""
        try:
            points = run.instance.volume_migration_frame(source, progress)
        except Exception as exc:
            self._failed[run.plugin_id] = f"迁移帧生成失败：{type(exc).__name__}: {exc}"
            self._finish_volume_migration(completed=False)
            return None
        if points is None:
            self._finish_volume_migration(completed=False)
            return None
        try:
            return validate_volume_intro_points(points, max_points=source.max_points)
        except VolumeIntroError as exc:
            self._failed[run.plugin_id] = f"迁移点集无效：{exc}"
            self._finish_volume_migration(completed=False)
            return None

    def _bind_migration_reveal(self, run, points, baseline) -> None:
        """用 V2 涌入第 0 帧的落位进度给每个可见体素定到达时间，并校准落位亮度。"""
        source = run.source_in
        count = int(np.asarray(points.positions).shape[0])
        if count != source.point_count:
            raise VolumeIntroError(
                f"迁移第 0 帧有 {count} 个点，与目标体素数 {source.point_count} 不一致。"
            )
        if baseline is None:
            raise VolumeIntroError("迁移揭示通道没有给出基线不透明度。")
        volume_session = run.volume_in
        origin_new, spacing = volume_session.world_frame()
        field = build_arrival_field(
            baseline,
            source.shape,
            origin=origin_new,
            spacing=spacing,
            targets=source.targets,
            landing=points.landing,
            width=INTRO_REVEAL_WIDTH,
            visible_threshold=INTRO_REVEAL_VISIBLE_THRESHOLD,
            distance_term=INTRO_REVEAL_DISTANCE_TERM,
        )
        run.reveal_in.bind(field.order, field.arrival, baseline)
        run.landing_alpha, run.landing_gain = self._intro_landing_alpha(run, baseline, field)
        run.baseline_in = None
        run.reveal_in_bound = True

    def _migration_out_rgba(self, run, points):
        """V1 流出粒子的 RGBA：颜色按 V1 色阶，不透明度用流出第 0 帧的校准值。"""
        level_info = getattr(run.volume_out, "level_info", None)
        if not level_info:
            raise VolumeIntroError("迁移缺少来源视图的体渲染色阶信息。")
        count = int(np.asarray(points.positions).shape[0])
        scalars = points.scalars if points.scalars is not None else np.ones(count, dtype=np.float32)
        scalars = np.asarray(scalars, dtype=np.float32)
        from bandscope.rendering.volume_intro import intro_rgba

        rgba = intro_rgba(scalars, run.cmap_out, level_info)
        if points.alpha is not None:
            rgba[:, 3] *= np.asarray(points.alpha, dtype=np.float32)
        else:
            rgba[:, 3] *= np.float32(points.opacity)
        alpha0 = run.out_alpha0
        if alpha0 is not None and alpha0.shape[0] == count:
            rgba[:, 3] *= alpha0
        return rgba

    def _migration_in_rgba(self, run, points, progress: float):
        """V2 涌入粒子的 RGBA：颜色按 V2 色阶，落位后降到体素等效不透明度再淡出。"""
        level_info = getattr(run.volume_in, "level_info", None)
        if not level_info:
            raise VolumeIntroError("迁移缺少目标视图的体渲染色阶信息。")
        count = int(np.asarray(points.positions).shape[0])
        scalars = points.scalars if points.scalars is not None else np.ones(count, dtype=np.float32)
        scalars = np.asarray(scalars, dtype=np.float32)
        from bandscope.rendering.volume_intro import intro_rgba

        rgba = intro_rgba(scalars, run.cmap_in, level_info)
        rgba[:, 3] *= self._intro_point_alpha(run, points, progress)
        return rgba

    def _draw_migration_out(self, run, points) -> bool:
        try:
            rgba = self._migration_out_rgba(run, points)
        except Exception as exc:
            self._failed[run.plugin_id] = f"迁移绘制失败：{exc}"
            return False
        return self._present_transition_points(
            run, run.overlay_out, points, rgba,
            name=MIGRATION_OUT_OVERLAY, total=run.source_out.point_count,
        )

    def _draw_migration_in(self, run, points, progress) -> bool:
        try:
            rgba = self._migration_in_rgba(run, points, progress)
        except Exception as exc:
            self._failed[run.plugin_id] = f"迁移绘制失败：{exc}"
            return False
        return self._present_transition_points(
            run, run.overlay_in, points, rgba,
            name=MIGRATION_IN_OVERLAY, total=run.source_in.point_count,
        )

    def _start_migration_timer(self) -> None:
        timer = self._migration_timer
        if timer is None:
            timer = QTimer()
            timer.setInterval(INTRO_FRAME_INTERVAL_MS)
            timer.timeout.connect(self._tick_volume_migration)
            self._migration_timer = timer
        timer.start()

    def _stop_migration_timer(self) -> None:
        timer = self._migration_timer
        if timer is not None:
            timer.stop()

    def _install_migration_observers(self, run) -> None:
        """两端的三维视图一交互就成对收尾：视角操作不该被动画挡住。"""
        run.observer_out_tag = self._add_migration_observer(run.plotter_out)
        run.observer_in_tag = self._add_migration_observer(run.plotter_in)

    def _add_migration_observer(self, plotter) -> Optional[object]:
        iren = getattr(plotter, "iren", None)
        if iren is None:
            return None
        try:
            return iren.add_observer(
                "StartInteractionEvent", self._on_migration_interaction
            )
        except Exception:
            return None

    def _remove_migration_observers(self, run) -> None:
        for plotter, tag in (
            (run.plotter_out, run.observer_out_tag),
            (run.plotter_in, run.observer_in_tag),
        ):
            run.observer_out_tag = None
            run.observer_in_tag = None
            if tag is None:
                continue
            iren = getattr(plotter, "iren", None)
            if iren is None:
                continue
            for name in ("remove_observer", "RemoveObserver"):
                remover = getattr(iren, name, None)
                if remover is None:
                    continue
                try:
                    remover(tag)
                    break
                except Exception:
                    continue

    def _on_migration_interaction(self, *_args) -> None:
        self.cancel_volume_migration()

    def _tick_volume_migration(self, points=None) -> None:
        """一帧：按真实流逝时间算全局进度，同时推进 V1 流出 / 长回与 V2 涌入点亮。

        单个定时器同步驱动两端：V1 在 ``0.00 ~ 0.55`` 画流出粒子（随后由到达场
        无粒子长回），V2 在 ``0.12 ~ 0.92`` 涌入点亮；进度 1 成对收尾。
        """
        run = self._migration
        if run is None:
            self._stop_migration_timer()
            return
        for volume_session, token in (
            (run.volume_out, run.scene_token_out),
            (run.volume_in, run.scene_token_in),
        ):
            if (
                volume_session is None
                or not getattr(volume_session, "active", False)
                or self._intro_scene_token(volume_session) != token
            ):
                self._finish_volume_migration(completed=False)
                return
        started = time.perf_counter()
        preroll = run.started_at is None
        if preroll:
            progress = 0.0
        else:
            elapsed = max(0.0, started - run.started_at)
            progress = min(1.0, elapsed / max(run.duration, 1e-9))
        out_points = None
        in_points = None
        if points is not None:
            try:
                out_points, in_points = points
            except (TypeError, ValueError):
                out_points = None
                in_points = None
        # V1：progress < 0.45 时到达场全部在窗口内，揭示不会点亮任何体素。
        if run.reveal_out is not None:
            try:
                run.reveal_out.advance(progress)
            except Exception as exc:
                self._failed[run.plugin_id] = f"迁移逐体素揭示失败：{type(exc).__name__}: {exc}"
                self._finish_volume_migration(completed=False)
                return
        if run.reveal_in is not None:
            try:
                run.reveal_in.advance(progress)
            except Exception as exc:
                self._failed[run.plugin_id] = f"迁移逐体素揭示失败：{type(exc).__name__}: {exc}"
                self._finish_volume_migration(completed=False)
                return
        if not run.out_done:
            if out_points is None:
                out_points = self._request_migration_points(run, run.source_out, progress)
                if out_points is None:
                    return
            if not self._draw_migration_out(run, out_points):
                self._finish_volume_migration(completed=False)
                return
            if progress >= MIGRATION_OUT_PHASE[1]:
                run.out_done = True
                if getattr(run.overlay_out, "active", False):
                    self._clear_overlay_slot(run.overlay_out, MIGRATION_OUT_OVERLAY, render=True)
        # 流出结束后 V1 只剩无粒子长回：揭示每帧都在写通道，必须让这个画布出图，
        # 否则长回会被冻结到收尾那一帧。流出阶段由粒子绘制顺带出图，这里不重复。
        if run.reveal_out is not None and (
            run.out_done or not getattr(run.overlay_out, "active", False)
        ):
            self._render_migration_side(run.plotter_out)
        # V2：0.12 之前严格保持空白；预演帧只绑定到达场，不画粒子。
        if not preroll and progress >= MIGRATION_IN_PHASE[0]:
            if in_points is None:
                in_points = self._request_migration_points(run, run.source_in, progress)
                if in_points is None:
                    return
            if not self._draw_migration_in(run, in_points, progress):
                self._finish_volume_migration(completed=False)
                return
        if not preroll:
            if run.frame_ms is None:
                run.frame_ms = []
            run.frame_ms.append((time.perf_counter() - started) * 1000.0)
            if len(run.frame_ms) > INTRO_FRAME_LOG_LIMIT:
                del run.frame_ms[: -INTRO_FRAME_LOG_LIMIT]
        if progress >= 1.0:
            self._finish_volume_migration(completed=True)

    @staticmethod
    def _render_migration_side(plotter) -> None:
        render = getattr(plotter, "render", None)
        if not callable(render):
            return
        try:
            render()
        except Exception as exc:
            print(f"Volume migration repaint failed: {exc}")

    def _finish_volume_migration(self, *, completed: bool) -> None:
        """成对收尾：停表、撤两端观察者、摘两端揭示通道、清两端叠加层、恢复可见性、

        两端各自补绘一帧，再对插件两侧来源各通知一次。任一侧被打断都走这里，
        所以 V1 不会停在掏空残帧、V2 不会停在空白残帧。
        """
        run = self._migration
        if run is None:
            return
        self._migration = None
        self._stop_migration_timer()
        self._remove_migration_observers(run)
        for reveal in (run.reveal_out, run.reveal_in):
            if reveal is None:
                continue
            try:
                reveal.finish()
            except Exception as exc:
                print(f"Volume migration reveal restore failed: {exc}")
        run.reveal_out = None
        run.reveal_in = None
        for overlay, name in (
            (run.overlay_out, MIGRATION_OUT_OVERLAY),
            (run.overlay_in, MIGRATION_IN_OVERLAY),
        ):
            if overlay is None:
                continue
            try:
                overlay.clear(render=False, name=name)
            except TypeError:
                try:
                    overlay.clear(render=False)
                except Exception:
                    pass
            except Exception:
                pass
        run.overlay_out = None
        run.overlay_in = None
        self._set_volume_visible(True, volume_session=run.volume_out)
        self._set_volume_visible(True, volume_session=run.volume_in)
        self._render_migration_side(run.plotter_out)
        self._render_migration_side(run.plotter_in)
        for source in (run.source_out, run.source_in):
            try:
                run.instance.on_volume_migration_finished(source, completed=completed)
            except Exception as exc:
                self._failed[run.plugin_id] = (
                    f"迁移收尾失败：{type(exc).__name__}: {exc}"
                )

    def migration_reveal_stats(self) -> Optional[dict]:
        """当前迁移的逐体素揭示状态（验收脚本读取）；没有在播放时返回 None。"""
        run = self._migration
        if run is None:
            return None
        frame_ms = run.frame_ms or []
        reveal_out = run.reveal_out
        reveal_in = run.reveal_in
        return {
            "kind": "migration",
            "views": [run.view_id_out, run.view_id_in],
            "out_visible_voxels": 0 if reveal_out is None else int(reveal_out.visible_count),
            "out_revealed_fraction": 0.0 if reveal_out is None else float(reveal_out.revealed_fraction),
            "in_visible_voxels": 0 if reveal_in is None else int(reveal_in.visible_count),
            "in_revealed_fraction": 0.0 if reveal_in is None else float(reveal_in.revealed_fraction),
            "bound": bool(run.reveal_in_bound),
            "landing_gain": float(run.landing_gain),
            "out_gain": float(run.out_gain),
            "frames": len(frame_ms),
            "frame_ms_max": float(max(frame_ms)) if frame_ms else 0.0,
            "frame_ms_median": float(np.median(frame_ms)) if frame_ms else 0.0,
            "preroll_ms": float(run.preroll_ms),
            "force_points": bool(run.force_points),
        }

    # ------------------------------------------------------------------
    # 刷新
    # ------------------------------------------------------------------
    def request_refresh(self, *, immediate: bool = False) -> None:
        """复用宿主既有的预览/正式刷新节流，不新建平行的刷新系统。"""
        window = self.window
        try:
            from bandscope.rendering.refresh_pipeline import RefreshCause, RenderQuality

            if immediate:
                window.request_refresh(
                    RefreshCause.TRANSFER_FUNCTION, RenderQuality.EXACT, immediate=True
                )
            else:
                window.request_refresh(RefreshCause.TRANSFER_FUNCTION, interactive=True)
        except Exception as exc:
            print(f"Plugin refresh request failed: {exc}")

    def notify(self, message: str, *, level: str = "info") -> None:
        window = self.window
        toast = getattr(window, "toast_manager", None)
        if toast is not None and hasattr(toast, "show"):
            try:
                toast.show(str(message))
                return
            except Exception:
                pass

    # -- 诊断 -----------------------------------------------------------
    def errors(self) -> Dict[str, str]:
        return dict(self._failed)

    def incompatible_records(self):
        return self.manager.incompatible()
