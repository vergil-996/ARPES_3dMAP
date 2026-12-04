# -*- coding: utf-8 -*-
"""「体素蜂群入场」扩展入口。

职责边界：

* 持有 :class:swarm.SwarmParams（总开关、时长、粒子数、磁力、旋进、散开范围、
  粒子尺寸），面板只是它的一层视图。
* 实现协议里的入场钩子：声明点数与时长、按宿主给的目标体素准备粒子状态、按进度
  交回纯数据点集。
* **不碰渲染、不碰 VTK、不改强度数组**：点集交给宿主校验和绘制，真实体素的显隐
  与淡入也由宿主负责。
"""
from __future__ import annotations

from typing import Any, Dict, Mapping, Optional

from PyQt5.QtWidgets import QWidget

from bandscope.extensions.api import (
    CAPABILITY_VOLUME_INTRO_OVERLAY,
    Plugin,
    VolumeIntroPoints,
    VolumeIntroSource,
)

from .swarm import SCHEMA_VERSION, SwarmParams, SwarmState, build_swarm, swarm_frame

LEVEL_INFO = "info"
LEVEL_WARNING = "warning"


class VoxelSwarmIntroPlugin(Plugin):
    """插件主体。宿主为每个页面各建一个实例。"""

    def __init__(self):
        self._host = None
        self._params = SwarmParams()
        self._panel: Optional[QWidget] = None
        self._swarm: Optional[SwarmState] = None

    # ------------------------------------------------------------------
    # 协议：面板
    # ------------------------------------------------------------------
    def create_panel(self, host):
        # 延迟导入：加载插件时不需要 Qt 控件类，只有真正挂载面板才建。
        from .controls import SwarmPanel

        self._host = host
        panel = SwarmPanel(self._params)
        panel.changed.connect(self._on_panel_changed)
        panel.replay_requested.connect(self._on_replay_requested)
        self._panel = panel
        return panel

    # ------------------------------------------------------------------
    # 协议：入场叠加层（API 4）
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
    # 协议：状态
    # ------------------------------------------------------------------
    def export_state(self) -> Dict[str, Any]:
        return self._params.to_state()

    def restore_state(self, state: Mapping[str, Any]) -> None:
        """恢复参数快照；容忍缺失、多余与类型不对的字段。"""
        if not state:
            return
        try:
            schema = int(state.get("schema", SCHEMA_VERSION))
        except (TypeError, ValueError):
            schema = SCHEMA_VERSION
        if schema > SCHEMA_VERSION:
            self._notify(
                "页面保存的参数来自更新的插件版本，已按当前版本尽力恢复。",
                LEVEL_WARNING,
            )
        self._params = SwarmParams.from_state(state)
        self._swarm = None
        self._refresh_panel()

    def reset_for_new_data(self) -> None:
        """换数据时只清掉绑定旧数据的粒子状态；参数与数据无关，保持不变。"""
        self._swarm = None

    def release(self) -> None:
        self._swarm = None
        self._panel = None
        self._host = None

    # ------------------------------------------------------------------
    # 内部
    # ------------------------------------------------------------------
    def _on_panel_changed(self) -> None:
        # 参数变了：下一次入场按新参数重新准备粒子，正在播放的不受影响。
        self._swarm = None

    def _on_replay_requested(self) -> None:
        host = self._host
        if host is None:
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

    def _refresh_panel(self) -> None:
        panel = self._panel
        if panel is None:
            return
        try:
            panel.refresh_from_state()
        except Exception:
            pass

    def _notify(self, message: str, level: str = LEVEL_INFO) -> None:
        host = self._host
        if host is None:
            return
        try:
            host.notify(message, level=level)
        except Exception:
            pass


#: 清单 `entry_point` 指向的名字；保留一个显式别名便于阅读。
PluginClass = VoxelSwarmIntroPlugin

__all__ = ["VoxelSwarmIntroPlugin", "PluginClass", CAPABILITY_VOLUME_INTRO_OVERLAY]
