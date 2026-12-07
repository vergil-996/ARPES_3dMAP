# -*- coding: utf-8 -*-
"""「体素蜂群入场」扩展入口。

职责边界：

* 持有 :class:swarm.SwarmParams（总开关、时长、粒子数、磁力、旋进、散开范围、
  粒子尺寸）。参数只在设置面板里编辑，面板只是它的一层视图。
* 实现协议里的入场钩子：声明点数与时长、按宿主给的目标体素准备粒子状态、按进度
  交回纯数据点集。
* **不碰渲染、不碰 VTK、不改强度数组**：点集交给宿主校验和绘制，真实体素的显隐
  与淡入也由宿主负责。

参数归属：

* 参数是**插件级设置**，唯一入口是插件管理里本插件条目末尾的「设置」（声明
  plugin_settings 能力）。宿主打开对话框前先用保存的默认值复位，这里由
  restore_settings 接收；「保存为新建默认值」经 export_settings 取走当前参数。
* 关闭对话框时宿主释放面板：未保存的改动在这里丢弃，参数回到已保存的默认值。
* 参数不再随页面保存：export_state 不再产出页面参数，restore_state 忽略旧页面与
  复现文件里保存的值。
"""
from __future__ import annotations

from typing import Any, Dict, Mapping, Optional

from PyQt5.QtWidgets import QWidget

from bandscope.extensions.api import (
    CAPABILITY_VOLUME_INTRO_OVERLAY,
    CAPABILITY_VOLUME_TRANSITION_OVERLAY,
    TRANSITION_KIND_ENTER,
    TRANSITION_KIND_EXIT,
    Plugin,
    VolumeIntroPoints,
    VolumeIntroSource,
)

from .swarm import (
    SCHEMA_VERSION,
    ExitState,
    SwarmParams,
    SwarmState,
    build_exit,
    build_swarm,
    exit_frame,
    swarm_frame,
)

LEVEL_INFO = "info"
LEVEL_WARNING = "warning"


class VoxelSwarmIntroPlugin(Plugin):
    """插件主体。参数是插件级设置；外观页卡片只提供重播入口。"""

    def __init__(self):
        self._host = None
        self._params = SwarmParams()
        self._panel: Optional[QWidget] = None
        self._settings_panel: Optional[QWidget] = None
        self._swarm: Optional[SwarmState] = None
        #: 正在准备的退场 / 吸回粒子状态；按来源 token 归属。
        self._exit: Optional[ExitState] = None
        self._enter: Optional[SwarmState] = None
        self._defaults_loaded = False

    # ------------------------------------------------------------------
    # 协议：面板
    # ------------------------------------------------------------------
    def create_panel(self, host):
        # 延迟导入：加载插件时不需要 Qt 控件类，只有真正挂载面板才建。
        from .controls import SwarmPanel

        self._host = host
        self._load_saved_defaults_once()
        panel = SwarmPanel()
        panel.replay_requested.connect(self._on_replay_requested)
        self._panel = panel
        return panel

    def create_settings_panel(self, host):
        """参数面板；宿主挂进插件管理里本插件的设置对话框并负责释放。"""
        # 延迟导入：与外观页卡片一样，只有真正要建面板时才导入控件类。
        from .settings_panel import SwarmSettingsPanel

        self._host = host
        self._load_saved_defaults_once()
        panel = SwarmSettingsPanel(self._params)
        panel.changed.connect(self._on_params_changed)
        # 面板销毁就是对话框关闭：只对当前这块面板生效，旧面板的销毁不能覆盖新面板的改动。
        panel.destroyed.connect(
            lambda *_args, closed=panel: self._on_settings_panel_destroyed(closed)
        )
        self._settings_panel = panel
        return panel

    # ------------------------------------------------------------------
    # 协议：设置（plugin_settings）
    # ------------------------------------------------------------------
    def export_settings(self) -> Dict[str, Any]:
        """当前参数；宿主「保存为新建默认值」时取走。"""
        return self._params.to_state()

    def restore_settings(self, state: Mapping[str, Any]) -> None:
        """按宿主保存的默认值复位参数；没有保存过就回到出厂默认。"""
        payload = dict(state or {})
        self._warn_newer_schema(payload)
        self._apply_params(SwarmParams.from_state(payload))

    # ------------------------------------------------------------------
    # 协议：入场叠加层（API 5）
    # ------------------------------------------------------------------
    def volume_intro_point_count(self) -> int:
        params = self._params.clamped()
        return int(params.points) if params.enabled else 0

    def volume_intro_duration(self) -> float:
        return float(self._params.clamped().duration)

    def on_volume_intro_started(self, source: VolumeIntroSource) -> None:
        try:
            self._swarm = build_swarm(source, self._params)
        except Exception as exc:
            self._swarm = None
            self._notify(f"蜂群准备失败，本次不播放入场效果：{exc}", LEVEL_WARNING)

    def volume_intro_frame(
        self, source: VolumeIntroSource, progress: float
    ) -> Optional[VolumeIntroPoints]:
        state = self._swarm
        if state is None or state.source_token != str(source.source_token):
            # 状态不属于这次入场（宿主换了数据，或准备阶段失败）：按协议返回 None。
            return None
        try:
            return swarm_frame(state, progress)
        except Exception as exc:
            self._notify(f"蜂群帧生成失败：{exc}", LEVEL_WARNING)
            return None

    def on_volume_intro_finished(
        self, source: VolumeIntroSource, *, completed: bool
    ) -> None:
        if self._swarm is not None and self._swarm.source_token == str(source.source_token):
            self._swarm = None

    # ------------------------------------------------------------------
    # 协议：体数据过渡叠加层（API 5）
    # ------------------------------------------------------------------
    def volume_transition_point_count(self, kind: str) -> int:
        params = self._params.clamped()
        if kind == TRANSITION_KIND_EXIT:
            return int(params.points) if params.exit_enabled else 0
        if kind == TRANSITION_KIND_ENTER:
            return int(params.points) if params.enabled else 0
        return 0

    def volume_transition_duration(self, kind: str) -> float:
        params = self._params.clamped()
        if kind == TRANSITION_KIND_EXIT:
            return float(params.exit_duration)
        if kind == TRANSITION_KIND_ENTER:
            return float(params.duration)
        return 0.0

    def on_volume_transition_started(self, source: VolumeIntroSource) -> None:
        try:
            if str(getattr(source, "kind", "")) == TRANSITION_KIND_EXIT:
                self._exit = build_exit(source, self._params)
            else:
                self._enter = build_swarm(source, self._params)
        except Exception as exc:
            self._exit = None
            self._enter = None
            self._notify(f"蜂群准备失败，本次不播放过渡效果：{exc}", LEVEL_WARNING)

    def volume_transition_frame(
        self, source: VolumeIntroSource, progress: float
    ) -> Optional[VolumeIntroPoints]:
        exiting = str(getattr(source, "kind", "")) == TRANSITION_KIND_EXIT
        state = self._exit if exiting else self._enter
        if state is None or state.source_token != str(source.source_token):
            # 状态不属于这次过渡（宿主换了数据，或准备阶段失败）：按协议返回 None。
            return None
        try:
            return exit_frame(state, progress) if exiting else swarm_frame(state, progress)
        except Exception as exc:
            self._notify(f"蜂群帧生成失败：{exc}", LEVEL_WARNING)
            return None

    def on_volume_transition_finished(
        self, source: VolumeIntroSource, *, completed: bool
    ) -> None:
        token = str(source.source_token)
        if self._exit is not None and self._exit.source_token == token:
            self._exit = None
        if self._enter is not None and self._enter.source_token == token:
            self._enter = None

    # ------------------------------------------------------------------
    # 协议：状态
    # ------------------------------------------------------------------
    def export_state(self) -> Dict[str, Any]:
        """参数不再随页面保存：统一由插件管理里的设置入口维护。"""
        return {}

    def restore_state(self, state: Mapping[str, Any]) -> None:
        """旧页面与复现文件里保存的参数不再生效；容忍并忽略。"""
        return None

    def reset_for_new_data(self) -> None:
        """换数据时只清掉绑定旧数据的粒子状态；参数与数据无关，保持不变。"""
        self._swarm = None
        self._exit = None
        self._enter = None

    def release(self) -> None:
        self._swarm = None
        self._exit = None
        self._enter = None
        self._panel = None
        self._settings_panel = None
        self._host = None

    # ------------------------------------------------------------------
    # 内部
    # ------------------------------------------------------------------
    def _load_saved_defaults_once(self) -> None:
        """第一次拿到宿主句柄时载入「保存为新建默认值」的参数。"""
        if self._defaults_loaded:
            return
        self._defaults_loaded = True
        saved = self._saved_defaults()
        if saved:
            self._params = SwarmParams.from_state(saved)

    def _saved_defaults(self) -> Dict[str, Any]:
        host = self._host
        if host is None:
            return {}
        try:
            return dict(host.defaults() or {})
        except Exception:
            return {}

    def _apply_params(self, params: SwarmParams) -> None:
        """换成新参数；确实变了才丢掉已准备的粒子，并同步仍然开着的设置面板。"""
        previous = self._params.to_state()
        self._params = params
        if params.to_state() != previous:
            # 参数变了：下一次入场与过渡按新参数重新准备粒子。
            self._swarm = None
            self._exit = None
            self._enter = None
        panel = self._live_settings_panel()
        if panel is not None:
            panel.set_params(params)

    def _warn_newer_schema(self, payload: Mapping[str, Any]) -> None:
        try:
            schema = int(payload.get("schema", SCHEMA_VERSION))
        except (TypeError, ValueError):
            schema = SCHEMA_VERSION
        if schema > SCHEMA_VERSION:
            self._notify(
                "保存的设置来自更新的插件版本，已按当前版本尽力恢复。",
                LEVEL_WARNING,
            )

    def _live_settings_panel(self):
        panel = self._settings_panel
        if panel is None:
            return None
        try:
            panel.isVisible()
        except RuntimeError:
            # 面板所属的窗口已经销毁：丢开引用即可。
            self._settings_panel = None
            return None
        return panel

    def _on_params_changed(self) -> None:
        # 参数变了：下一次入场与过渡按新参数重新准备粒子。
        self._swarm = None
        self._exit = None
        self._enter = None

    def _on_settings_panel_destroyed(self, panel) -> None:
        """设置对话框关闭：未保存的改动丢弃，参数回到已保存的默认值。"""
        if self._settings_panel is not panel:
            return
        self._settings_panel = None
        try:
            self._apply_params(SwarmParams.from_state(self._saved_defaults()))
        except Exception:
            pass

    def _on_replay_requested(self) -> None:
        host = self._host
        if host is None:
            return
        if not self._params.clamped().enabled:
            self._notify(
                "入场效果已在插件设置里关闭；到插件管理里本插件的「设置」重新开启后才能重播。",
                LEVEL_INFO,
            )
            return
        try:
            started = bool(host.replay_volume_intro())
        except Exception as exc:
            self._notify(f"无法重播入场效果：{exc}", LEVEL_WARNING)
            return
        if not started:
            self._notify(
                "入场效果没有启动：请确认当前是三维视图，且数据体已经加载。", LEVEL_INFO
            )

    def _notify(self, message: str, level: str = LEVEL_INFO) -> None:
        host = self._host
        if host is None:
            return
        try:
            host.notify(message, level=level)
        except Exception:
            pass


#: 清单 entry_point 指向的名字；保留一个显式别名便于阅读。
PluginClass = VoxelSwarmIntroPlugin

__all__ = [
    "VoxelSwarmIntroPlugin",
    "PluginClass",
    CAPABILITY_VOLUME_INTRO_OVERLAY,
    CAPABILITY_VOLUME_TRANSITION_OVERLAY,
]
