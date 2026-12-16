# -*- coding: utf-8 -*-
"""「体素蜂群入场」扩展入口。

职责边界：

* 持有 :class:swarm.SwarmParams（总开关、时长、粒子数、磁力、旋进、散开范围、
  粒子尺寸）。参数只在设置面板里编辑，面板只是它的一层视图。
* 实现协议里的入场、过渡与双视图迁移钩子：声明点数与时长、按宿主给的目标体素
  准备粒子状态、按进度交回纯数据点集。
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

from typing import Any, Dict, Mapping, Optional, Tuple

from PyQt5.QtWidgets import QWidget

from bandscope.extensions.api import (
    CAPABILITY_VOLUME_INTRO_OVERLAY,
    CAPABILITY_VOLUME_MIGRATION_OVERLAY,
    CAPABILITY_VOLUME_TRANSITION_OVERLAY,
    TRANSITION_KIND_ENTER,
    TRANSITION_KIND_EXIT,
    TRANSITION_KIND_MIGRATE_IN,
    TRANSITION_KIND_MIGRATE_OUT,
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
    build_migrate_in,
    build_migrate_out,
    build_swarm,
    exit_frame,
    migrate_in_frame,
    migrate_out_frame,
    swarm_frame,
)

LEVEL_INFO = "info"
LEVEL_WARNING = "warning"


def _migration_kind(source) -> Optional[str]:
    """迁移来源的方向；不是迁移钩子的 kind 时返回 None。"""
    kind = str(getattr(source, "kind", ""))
    if kind in (TRANSITION_KIND_MIGRATE_OUT, TRANSITION_KIND_MIGRATE_IN):
        return kind
    return None


class VoxelSwarmIntroPlugin(Plugin):
    """插件主体。参数是插件级设置，唯一入口是插件管理里本插件的「设置」。"""

    def __init__(self):
        self._host = None
        self._params = SwarmParams()
        self._settings_panel: Optional[QWidget] = None
        self._swarm: Optional[SwarmState] = None
        #: 正在准备的退场 / 吸回粒子状态；按来源 token 归属。
        self._exit: Optional[ExitState] = None
        self._enter: Optional[SwarmState] = None
        #: 双视图迁移的粒子状态：``(source_token, kind)`` → 流出 / 涌入状态。
        #: 流出端与涌入端属于两个视图、两个 token，必须同时存活互不覆盖。
        self._migrations: Dict[Tuple[str, str], Any] = {}
        self._defaults_loaded = False

    # ------------------------------------------------------------------
    # 协议：面板
    # ------------------------------------------------------------------
    def create_panel(self, host):
        """不提供三维视图「外观」页卡片：返回 None，宿主按「无面板」处理。

        仍然接下宿主句柄并载入已保存的默认值：入场与过渡准备失败时的提示要靠它，
        参数也要在第一次渲染之前就位。
        """
        self._host = host
        self._load_saved_defaults_once()
        return None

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
    # 协议：双视图定向迁移叠加层（API 5）
    # ------------------------------------------------------------------
    def volume_migration_point_count(self) -> int:
        """双视图迁移的粒子数；关闭「裁剪 / 裁空退场」开关时不参与迁移。

        迁移属于过渡类效果，复用退场开关；入场主开关只管加载后的入场，不影响迁移。
        """
        params = self._params.clamped()
        return int(params.points) if params.exit_enabled else 0

    def volume_migration_duration(self) -> float:
        """迁移时间轴复用退场时长：整段接力要短促，停留太久会显得拖沓。"""
        return float(self._params.clamped().exit_duration)

    def on_volume_migration_started(self, source: VolumeIntroSource) -> None:
        """按方向准备流出 / 涌入状态，按 (token, kind) 存放。"""
        kind = _migration_kind(source)
        if kind is None:
            return
        key = (str(source.source_token), kind)
        try:
            if kind == TRANSITION_KIND_MIGRATE_OUT:
                self._migrations[key] = build_migrate_out(source, self._params)
            else:
                self._migrations[key] = build_migrate_in(source, self._params)
        except Exception as exc:
            self._migrations.pop(key, None)
            self._notify(f"蜂群迁移准备失败，本次不播放迁移效果：{exc}", LEVEL_WARNING)

    def volume_migration_frame(
        self, source: VolumeIntroSource, progress: float
    ) -> Optional[VolumeIntroPoints]:
        kind = _migration_kind(source)
        if kind is None:
            return None
        token = str(source.source_token)
        state = self._migrations.get((token, kind))
        if state is None or state.source_token != token:
            # 状态不属于这一端（宿主换了数据，或准备阶段失败）：按协议返回 None。
            return None
        try:
            if kind == TRANSITION_KIND_MIGRATE_OUT:
                return migrate_out_frame(state, progress)
            return migrate_in_frame(state, progress)
        except Exception as exc:
            self._notify(f"蜂群帧生成失败：{exc}", LEVEL_WARNING)
            return None

    def on_volume_migration_finished(
        self, source: VolumeIntroSource, *, completed: bool
    ) -> None:
        kind = _migration_kind(source)
        if kind is None:
            return
        self._migrations.pop((str(source.source_token), kind), None)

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
        self._migrations.clear()

    def release(self) -> None:
        self._swarm = None
        self._exit = None
        self._enter = None
        self._migrations.clear()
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
            # 参数变了：下一次入场、过渡与迁移按新参数重新准备粒子。
            self._swarm = None
            self._exit = None
            self._enter = None
            self._migrations.clear()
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
        # 参数变了：下一次入场、过渡与迁移按新参数重新准备粒子。
        self._swarm = None
        self._exit = None
        self._enter = None
        self._migrations.clear()

    def _on_settings_panel_destroyed(self, panel) -> None:
        """设置对话框关闭：未保存的改动丢弃，参数回到已保存的默认值。"""
        if self._settings_panel is not panel:
            return
        self._settings_panel = None
        try:
            self._apply_params(SwarmParams.from_state(self._saved_defaults()))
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


#: 清单 entry_point 指向的名字；保留一个显式别名便于阅读。
PluginClass = VoxelSwarmIntroPlugin

__all__ = [
    "VoxelSwarmIntroPlugin",
    "PluginClass",
    CAPABILITY_VOLUME_INTRO_OVERLAY,
    CAPABILITY_VOLUME_MIGRATION_OVERLAY,
    CAPABILITY_VOLUME_TRANSITION_OVERLAY,
]
