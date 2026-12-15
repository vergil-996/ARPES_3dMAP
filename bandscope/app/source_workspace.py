"""多数据源工作区：会话状态换入换出与新增 / 切换 / 关闭事务。

主窗口只保留一套控件、渲染器和插件实例；"当前是哪份数据"由
:class:`~bandscope.core.source_session.SourceSessionManager` 决定。本模块负责：

- 把随数据源变化的窗口状态整体捕获 / 安装（数组按引用保存）；全局分组及其
  页面副本不进入会话状态包，切源时保持不变，副本激活时按页面归属切回所属源；
- 新数据先独立准备，成功后才登记会话；失败不改变已有会话；轴重设复用同一事务，
  只有原始主页时更新当前源，已有分析时新增源；Kx / Ky 与能量定标只换坐标并原位保留页面与源；
- 切源时先提交当前页、保存旧源状态、失效旧源显示任务与交互对象，再绑定目标
  会话，最后只触发一次页面激活与刷新；
- 根视图删除走源级关闭事务：先摘页面记录再清理，避免逐页删除时误激活。

不在这里做的事：页面内部参数（每个页面的 ``control_state``、裁剪、轴标题、
插件页参数）仍由页面自己保存；插件面板状态由宿主导出 / 恢复。
"""
from __future__ import annotations

import copy
from typing import Optional

from PyQt5.QtCore import Qt
from PyQt5.QtWidgets import QApplication, QDialog, QMessageBox

from bandscope.core.analyzer_core import AnalyzerCore
from bandscope.core.axis_interval import FourthAxisDragSettings
from bandscope.core.drawing_ratio import (
    DrawingRatio,
    rotation_allowed,
    slice_aspect,
    source_default,
    source_lengths,
    world_spacing,
)
from bandscope.core.source_session import (
    ENTRY_MAT,
    ENTRY_NPZ,
    SourceSessionManager,
    new_session_id,
)
from bandscope.ui.axis_title_controller import AxisTitleState
from bandscope.ui.result_workspace import AnalysisPageSpec, unique_title_among

#: 未加载任何数据时的缓存命名空间。
EMPTY_NAMESPACE = "__empty__"

#: 状态包里标记"这个属性当时不存在"。
_MISSING = object()


class SourceWorkspaceMixin:
    """会话级工作区事务；与主窗口的其它 mixin 共用同一份窗口状态。"""

    #: 随数据源整体换入换出的窗口属性。数组、页面和缓存都按引用保存，
    #: 不做深拷贝（内存保留策略）；窗口级共享对象（计算后端、剪贴板、
    #: 派生卷缓存、旋转缓存）不在此列。
    SOURCE_STATE_ATTRS = (
        "core",
        "base_raw_data",
        "base_coords",
        "original_raw_data",
        "original_coords",
        "clip_ranges",
        "home_slice_info",
        "precise_logical_bounds",
        "last_synced_slice_texts",
        "active_page_spec",
        "last_visual_page_id",
        "global_denoise_methods",
        "shared_denoised_raw_data",
        "shared_denoise_signature",
        "shared_denoise_version",
        "data_scopes",
        "_scope_generation",
        "_scope_data_cache",
        "_scope_committed_signatures",
        "_pending_denoise_methods",
        "_pending_denoise_signature",
        "_pending_denoise_scope_id",
        "_pending_scope_denoise_keys",
        "_pending_roi_scope_id",
        "axis_space",
        "axis_interval",
        "time_space",
        "time_interval",
        "loaded_npz_stem",
        "rotation_angle",
        "_rendered_rotation_angle",
        "_axis_prefix_cache",
        "_second_derivative_volume_cache",
        "_restored_publication",
        "_restored_recipe_views",
        "_recipe_scene_pending",
        "_recipe_derived_results",
        "_recipe_origins",
        "_recipe_origin_errors",
        "axis_title_state",
        "_saved_3d_camera_position",
        "_camera_e_flip_applied",
        "_last_compute_backend",
        "_last_ui_transfer_signature",
        "_render_exact_ready",
        "_enhancement_cache",
        "_enhancement_roi_data_cache",
        "_enhancement_roi_result",
    )

    # ------------------------------------------------------------------
    # 初始化
    # ------------------------------------------------------------------
    def _init_source_workspaces(self):
        self.source_manager = SourceSessionManager()
        #: 新源准备期间暂存的会话标识；提交成功前不进入管理器。
        self._source_pending_id: Optional[str] = None
        self._source_switching = False
        #: 新数据首次 3D 渲染后再重置视角：加载途中还没有体积，reset_camera 会取错景。
        self._pending_default_camera = False
        #: 新数据首次 3D 渲染后播放入场叠加层（插件能力）；由主窗口在渲染后取走。
        self._pending_volume_intro = False
        #: 新页三维渲染完成后播放的体数据过渡（退场 / 吸回）；由主窗口在渲染后取走。
        self._pending_volume_transition = None
        #: 上一次三维渲染的页面规格；用于判断「切回来源页」时是否吸回。
        self._last_3d_spec = None
        #: 记录切源触发了几次页面激活 / 刷新，供验收脚本核对"只一次"。
        self._source_activation_count = 0

    # ------------------------------------------------------------------
    # 缓存命名空间与预算
    # ------------------------------------------------------------------
    def _source_cache_namespace(self) -> str:
        pending = self.__dict__.get("_source_pending_id")
        if pending:
            return str(pending)
        manager = self.__dict__.get("source_manager")
        active = manager.active_id if manager is not None else None
        return str(active) if active else EMPTY_NAMESPACE

    def _global_denoise_page_id(self) -> str:
        namespace = self._source_cache_namespace()
        if namespace == EMPTY_NAMESPACE:
            # 未加载任何数据源（含测试替身）时沿用原标识。
            return self.GLOBAL_DENOISE_PAGE_ID
        return f"{self.GLOBAL_DENOISE_PAGE_ID}:{namespace}"

    def _scope_denoise_page_id(self, scope_id) -> str:
        namespace = self._source_cache_namespace()
        if namespace == EMPTY_NAMESPACE:
            return f"{self.SCOPE_DENOISE_PAGE_PREFIX}{scope_id}"
        return f"{self.SCOPE_DENOISE_PAGE_PREFIX}{namespace}:{scope_id}"

    def _rebalance_scope_cache_budgets(self):
        """可重建 CPU 缓存共用一份全应用预算，不随源数倍增。"""
        from bandscope.processing.compute_backends import recommended_host_cache_budget

        manager = self.__dict__.get("source_manager")
        sessions = list(manager) if manager is not None else []
        share = max(1, int(recommended_host_cache_budget()) // max(1, len(sessions) or 1))
        for session in sessions:
            cache = (session.state or {}).get("_scope_data_cache")
            setter = getattr(cache, "set_budget", None)
            if callable(setter):
                setter(share)
        active_cache = self.__dict__.get("_scope_data_cache")
        setter = getattr(active_cache, "set_budget", None)
        if callable(setter) and not sessions:
            setter(share)

    def _drop_session_cache_entries(self, session_id):
        """关闭源时驱逐只属于它的可重建缓存。"""
        manager = self.__dict__.get("source_manager")
        session = manager.get(session_id) if manager is not None else None
        state = session.state if session is not None else None
        cache = (state or {}).get("_scope_data_cache")
        if cache is not None:
            cache.clear()
        # 派生卷 / 旋转缓存以数组身份为键：源关闭后整表重算最省心。
        self._computed_volume_cache.clear()
        self._rotation_cache.clear()

    # ------------------------------------------------------------------
    # 状态捕获 / 安装
    # ------------------------------------------------------------------
    def _plugin_panel_state(self):
        session = self._plugin_session()
        if session is None:
            return {}
        return session.export_panel_state()

    def _capture_source_state(self) -> dict:
        """捕获当前窗口状态；不复制数组，只保存引用。"""
        state = {}
        for name in self.SOURCE_STATE_ATTRS:
            state[name] = self.__dict__.get(name, _MISSING)
        workspace = self.left_workspace
        state["workspace"] = workspace.export_source_state()
        state["camera"] = self._current_3d_camera_position()
        state["plugin_panel"] = self._plugin_panel_state()
        state["denoise_controls"] = self._capture_global_denoise_control_state()
        from bandscope.rendering.render_core import VisualEngine

        state["locked_range"] = VisualEngine.locked_data_range()
        return state

    def _install_source_state(self, state) -> None:
        """把状态包换回窗口；阻断控件信号，激活与刷新由调用方统一触发一次。"""
        state = state or {}
        for name in self.SOURCE_STATE_ATTRS:
            value = state.get(name, _MISSING)
            if value is not _MISSING:
                setattr(self, name, value)
        self.left_workspace.install_source_state(state.get("workspace") or {})
        denoise_state = state.get("denoise_controls")
        if denoise_state is not None:
            self.page_render.restore_state(
                self._render_state_with_global_denoise(
                    self.page_render.export_state(),
                    denoise_state,
                ),
                block_signals=True,
            )
            self.page_control_blank.restore_state(
                self._detail_state_with_global_denoise(
                    self.page_control_blank.export_state(),
                    denoise_state,
                ),
                block_signals=True,
            )
        spec = self.left_workspace.current_spec()
        self.active_page_spec = spec
        if spec is not None and spec.page_kind != "control_panel":
            self.last_visual_page_id = spec.page_id
        elif self.left_workspace.home_page_id is not None:
            self.last_visual_page_id = self.left_workspace.home_page_id
        camera = state.get("camera")
        self._saved_3d_camera_position = camera
        if camera is not None:
            try:
                self.plotter.camera_position = camera
            except Exception:
                pass
        session = self._plugin_session()
        if session is not None:
            session.restore_panel_state(state.get("plugin_panel") or {})
        from bandscope.rendering.render_core import VisualEngine

        VisualEngine._locked_data_range = state.get("locked_range")
        # 切到已有数据源只恢复它自己的相机；不要让上一次新源准备的默认取景
        # 标记残留到这里。
        self._pending_default_camera = False

    def _store_active_session(self):
        """提交当前编辑并保存活动会话；不改变活动源。"""
        manager = self.__dict__.get("source_manager")
        session = manager.active() if manager is not None else None
        if session is None:
            return None
        self._persist_active_page_state()
        state = self._capture_source_state()
        session.state = state
        workspace = self.left_workspace
        session.home_page_id = workspace.home_page_id
        session.target_page_id = state["workspace"]["current"]
        group_pages = workspace._group_page_specs()
        manager.register_pages(
            session.session_id,
            self._local_workspace_page_ids()
            + [page_id for page_id in session.page_ids if page_id in group_pages],
            home_page_id=workspace.home_page_id,
        )
        return session

    # ------------------------------------------------------------------
    # 切换
    # ------------------------------------------------------------------
    def _invalidate_pending_tasks(self):
        """切源使显示预览与未完成去噪失效；配置保留，切回按需重算。"""
        # 按源标识作废在途刷新（切源与同源换 core 都覆盖），并停掉正在排队的批量
        # 重渲染：之后的定时回调不能再把焦点抢回旧源或旧视图。
        cancel_source = getattr(self.refresh_coordinator, "cancel_source", None)
        if callable(cancel_source):
            cancel_source(self._active_source_id())
        controller = self.__dict__.get("view_controller")
        cancel_bulk = getattr(controller, "cancel_bulk_refresh", None)
        if callable(cancel_bulk):
            cancel_bulk()
        self._invalidate_enhancement_roi()
        self._invalidate_display_statistics()
        spec = self.__dict__.get("active_page_spec")
        page_id = getattr(spec, "page_id", None)
        if page_id:
            self.refresh_coordinator.cancel_page(page_id)
        self.refresh_coordinator.cancel_page(self._global_denoise_page_id())
        for scope_id in list(self.__dict__.get("data_scopes") or {}):
            self.refresh_coordinator.cancel_page(self._scope_denoise_page_id(scope_id))
        self._pending_denoise_methods = None
        self._pending_denoise_signature = None
        self._pending_denoise_scope_id = None
        self._pending_scope_denoise_keys = set()
        self._pending_roi_scope_id = None

    def _finish_rotation_interaction(self):
        overlay = getattr(self, "canvas_tool_overlay", None)
        if overlay is not None:
            overlay.close_rotation_panel()

    def _clear_interaction_objects(self):
        """换源前清掉只对旧场景有效的交互对象（不改页面参数）。"""
        self._clear_enhancement_interaction()
        self._invalidate_enhancement_roi()
        self._invalidate_display_statistics()
        for name in ("crop_controller", "selection_controller"):
            controller = self.__dict__.get(name)
            if controller is not None:
                # 收起浮窗并停用：旧场景的草稿 / 盒框不跨源显示。
                controller.deactivate()
        # 两个工具都停了：工具条按钮同步置灰（不经过模式入口，避免在这里重画盒框）。
        sync_buttons = getattr(self, "_sync_box_tool_buttons", None)
        if callable(sync_buttons):
            sync_buttons(getattr(self, "_box_mode", lambda: "none")())
        self._clear_axis_crop_interaction(redraw=False)
        self._reset_axis_title_interaction()
        self._clear_interactive_box()
        self.current_render_context = None
        self._enhancement_cache = None

    def activate_source(self, session_id) -> bool:
        """切到指定数据源；返回是否真的发生切换。"""
        manager = self.__dict__.get("source_manager")
        if manager is None or self.__dict__.get("_source_switching"):
            return False
        session = manager.get(session_id)
        if session is None or manager.is_closing(session_id):
            return False
        if manager.is_active(session_id):
            return False

        self._source_switching = True
        try:
            # 1. 提交旧编辑，再失效旧源任务并清理其交互对象。
            self._finish_rotation_interaction()
            self._invalidate_pending_tasks()
            self._clear_interaction_objects()
            # 2. 提交并保存旧源（页面、插件、相机、导航）。
            self._store_active_session()
            # 3. 绑定目标会话：阻断信号安装控件。
            if not manager.set_active(session_id):
                return False
            self._install_source_state(session.state)
            # 4. 只触发一次页面绑定与刷新。
            self._activate_current_session()
            self._sync_source_switcher()
        finally:
            self._source_switching = False
        return True

    def _activate_current_session(self):
        """一次切源只走这里一次：恢复控件 → 页面激活 → 单次刷新。"""
        self._source_activation_count += 1
        self._sync_rotation_availability()
        workspace = self.left_workspace
        spec = workspace.current_spec()
        self.active_page_spec = spec
        if spec is not None and spec.page_kind != "control_panel":
            self.last_visual_page_id = spec.page_id

        self._syncing_controls = True
        try:
            if spec is not None:
                # 不同数据源的时间轴长度可以不同：先按本源的形状落定滑条范围，
                # 再用页面保存的控件状态恢复帧号与积分区间。
                if self.core.raw_data is not None:
                    self._configure_loaded_time_controls(self.core.raw_data.shape)
                self._sync_controls_from_page(spec)
                # _restore_page_ui_state 会自己开关该标志，这里重新压住后续绑定。
                self._syncing_controls = True
                if self.core.raw_data is not None:
                    self.update_ax_slider_range()
                    self._sync_slice_edits_from_logical_bounds(
                        self.precise_logical_bounds or self.clip_ranges
                    )
                self._bind_axis_interval(spec, animate=False)
                self._update_time_slider_state()
                self._activate_crop_context(spec, None)
            self._update_time_slider_state()
            self._configure_time_controls()
        finally:
            self._syncing_controls = False

        if spec is not None:
            self._request_scope_denoise_if_needed(spec)
        self._update_statusbar()
        self._update_export_button_states()
        self._update_screenshot_tooltip()
        self.global_refresh()

    # ------------------------------------------------------------------
    # 新增
    # ------------------------------------------------------------------
    def _begin_source_transaction(self) -> Optional[str]:
        """保存旧源并把工作区摘成空白，返回旧活动源标识。

        旧源的页面对象原样留在它的状态包里，这里不发 ``page_closed``：它们没有
        被删除，只是暂时不显示。
        """
        previous_id = None
        manager = self.__dict__.get("source_manager")
        if manager is not None:
            previous_id = manager.active_id
            if previous_id is not None:
                self._finish_rotation_interaction()
                self._invalidate_pending_tasks()
                self._clear_interaction_objects()
                self._store_active_session()
        self.left_workspace.detach_source_state()
        self._source_pending_id = new_session_id()
        return previous_id

    def _commit_source_transaction(
        self,
        previous_id,
        *,
        entry_kind,
        entry_path,
        primary_path,
        alias=None,
        reset_camera=False,
        target_page_id=None,
    ):
        """登记新源并切换过去；失败由调用方回滚到 ``previous_id``。"""
        manager = self.__dict__.get("source_manager")
        session_id = self._source_pending_id
        if manager is None or session_id is None:
            raise RuntimeError("数据源事务尚未开始。")

        workspace = self.left_workspace
        if target_page_id in workspace.page_specs and workspace.current_page_id != target_page_id:
            # 只落定当前页，不发出激活回调：提交事务统一触发一次绑定与刷新。
            workspace.current_page_id = target_page_id
            workspace._refresh_navigation_layout()
        state = self._capture_source_state()
        session = None
        try:
            session = manager.add(
                entry_kind=entry_kind,
                entry_path=entry_path,
                primary_path=primary_path,
                alias=alias,
                session_id=session_id,
                state=state,
                activate=True,
            )
            session.target_page_id = workspace.current_page_id
            manager.register_pages(
                session_id,
                self._local_workspace_page_ids(),
                home_page_id=workspace.home_page_id,
            )
            self._sync_source_home_title(session)
        except Exception:
            if session is not None:
                manager.close(session.session_id)
            raise
        self._source_pending_id = None
        self._rebalance_scope_cache_budgets()
        if reset_camera:
            # 不在提交时立刻 reset_camera：此时场景里还没有体积，取景会落在空包围盒。
            self._pending_default_camera = True
        self._sync_source_switcher()
        self._activate_current_session()
        return session

    def _commit_inactive_source_transaction(
        self, previous_id, *, entry_kind, entry_path, primary_path, alias=None,
    ):
        """登记新源但不切过去：恢复原活动源的窗口状态，当前显示页保持不变。"""
        manager = self.__dict__.get("source_manager")
        session_id = self._source_pending_id
        if manager is None or session_id is None:
            raise RuntimeError("数据源事务尚未开始。")

        workspace = self.left_workspace
        state = self._capture_source_state()
        session = None
        try:
            session = manager.add(
                entry_kind=entry_kind,
                entry_path=entry_path,
                primary_path=primary_path,
                alias=alias,
                session_id=session_id,
                state=state,
                activate=False,
            )
            session.target_page_id = workspace.current_page_id
            manager.register_pages(
                session_id,
                self._local_workspace_page_ids(),
                home_page_id=workspace.home_page_id,
            )
            self._sync_source_home_title(session)
        except Exception:
            if session is not None:
                manager.close(session.session_id)
            raise
        self._source_pending_id = None
        self._rebalance_scope_cache_budgets()
        previous = manager.get(previous_id) if previous_id is not None else None
        if previous is None:
            previous = manager.active()
        if previous is not None and previous.session_id != session.session_id:
            self._install_source_state(previous.state)
        self._sync_source_switcher()
        self._activate_current_session()
        return session

    def _abort_source_transaction(self, previous_id):
        """回滚半成品新源：丢弃暂存标识，回到旧源状态。"""
        pending = self._source_pending_id
        self._source_pending_id = None
        manager = self.__dict__.get("source_manager")
        if manager is not None and pending is not None and manager.has_session(pending):
            manager.close(pending)
        self._reset_working_state()
        if manager is not None and previous_id is not None and manager.get(previous_id) is not None:
            manager.activate_fallback(previous_id)
            self._install_source_state(manager.get(previous_id).state)
            self._activate_current_session()
        else:
            self._reset_empty_workspace()
        self._sync_source_switcher()

    def _current_source_has_analysis(self):
        manager = self.__dict__.get("source_manager")
        session = manager.active() if manager is not None else None
        if session is None:
            return False
        home_id = session.home_page_id or self.left_workspace.home_page_id
        return any(str(page_id) != str(home_id) for page_id in session.page_ids)

    def on_fourth_axis_settings_changed(self, docking, continuous_pan):
        manager = self.__dict__.get("source_manager")
        session = manager.active() if manager is not None else None
        if session is None:
            return False
        try:
            settings = FourthAxisDragSettings(str(docking), str(continuous_pan))
        except ValueError:
            return False
        session.fourth_axis_drag = settings
        controller = self.__dict__.get("time_interval_controller")
        if controller is not None:
            controller.set_fourth_axis_drag(settings)
        self._update_statusbar()
        return True

    # ------------------------------------------------------------------
    # 绘制比例
    # ------------------------------------------------------------------
    def _active_drawing_ratio(self):
        """活动数据源的绘制比例；没有会话时按默认比例。"""

        manager = self.__dict__.get("source_manager")
        session = manager.active() if manager is not None else None
        return getattr(session, "drawing_ratio", None) or DrawingRatio()

    def _drawing_default(self):
        """活动数据源的默认比例判定结果（分支、每轴单位与跨度）。"""

        core = self.__dict__.get("core")
        return None if core is None else source_default(core)

    def _drawing_lengths(self):
        """活动数据源当前生效的三轴世界长度。"""

        core = self.__dict__.get("core")
        return None if core is None else source_lengths(core, self._active_drawing_ratio())

    def _drawing_spacing(self, full_shape):
        """完整数据域每个采样点的世界间距；拿不到时返回 None，由调用方回退历史值。"""

        lengths = self._drawing_lengths()
        if lengths is None or full_shape is None:
            return None
        try:
            return world_spacing(full_shape, lengths)
        except (TypeError, ValueError, IndexError):
            return None

    def _drawing_aspect(self, slice_axis):
        """二维切片的数值宽高比；必须用完整数据域的坐标，裁剪页才不会跑偏。"""

        core = self.__dict__.get("core")
        lengths = self._drawing_lengths()
        if core is None or lengths is None:
            return None
        return slice_aspect(slice_axis, getattr(core, "coords", None), lengths)

    def _rotation_allowed(self):
        """2D 实时旋转的可用条件：X / Y 单位相同（或都无单位）且未被拉成不同倍率。"""

        core = self.__dict__.get("core")
        if core is None:
            return True
        return rotation_allowed(
            getattr(core, "coord_units", None), self._active_drawing_ratio()
        )

    def _reframe_3d_camera(self, old_lengths, new_lengths):
        """比例变化后包围盒形状变了：保持观察方向，按新旧包围球半径比重新取景。"""

        plotter = self.__dict__.get("plotter")
        if plotter is None or old_lengths is None or new_lengths is None:
            return False
        try:
            import numpy as np

            camera = plotter.camera
            position = np.asarray(camera.position, dtype=float)
            focal = np.asarray(camera.focal_point, dtype=float)
            direction = position - focal
            distance = float(np.linalg.norm(direction))
            old_radius = 0.5 * float(np.linalg.norm(np.asarray(old_lengths, dtype=float)))
            new_radius = 0.5 * float(np.linalg.norm(np.asarray(new_lengths, dtype=float)))
            if distance <= 0.0 or old_radius <= 0.0 or new_radius <= 0.0:
                return False
            scale = new_radius / old_radius
            new_center = 0.5 * np.asarray(new_lengths, dtype=float)
            camera.focal_point = tuple(float(value) for value in new_center)
            camera.position = tuple(
                float(value) for value in (new_center + direction * scale)
            )
            if getattr(camera, "parallel_projection", False):
                camera.parallel_scale = float(camera.parallel_scale) * scale
        except Exception:
            return False
        return True

    def _sync_rotation_availability(self):
        """X / Y 缩放不等时禁用 2D 实时旋转，并说明原因。

        旋转在索引空间里做，显示按世界长度贴图；两轴缩放不等时屏幕上的旋转角会
        变形，所以只有相等时才允许旋转。
        """

        overlay = self.__dict__.get("canvas_tool_overlay")
        if overlay is None:
            return
        allowed = bool(self._rotation_allowed())
        reason = (
            "Z 轴旋转"
            if allowed
            else "X 与 Y 的单位不同，或两者被拉成不同绘制比例：旋转后的图形会变形，已禁用。"
        )
        for name in ("rotation_button", "rotation_panel"):
            widget = getattr(overlay, name, None)
            if widget is None:
                continue
            try:
                widget.setEnabled(allowed)
                widget.setToolTip(reason)
            except Exception:
                continue

    def on_drawing_ratio_changed(self, ratio):
        """写入活动会话的绘制比例并刷新该源全部视图；非法值保持原值。"""

        manager = self.__dict__.get("source_manager")
        session = manager.active() if manager is not None else None
        if session is None:
            return False
        try:
            updated = (
                ratio if isinstance(ratio, DrawingRatio)
                else DrawingRatio.from_mapping(ratio)
            )
        except (AttributeError, TypeError, ValueError):
            return False
        previous = self._drawing_lengths()
        session.drawing_ratio = updated
        self._reframe_3d_camera(previous, self._drawing_lengths())
        self._sync_rotation_availability()
        from bandscope.rendering.refresh_pipeline import RefreshCause, RenderQuality

        self.request_refresh(RefreshCause.DATA_SOURCE, RenderQuality.EXACT, immediate=True)
        return True

    def on_source_assignment_requested(self):
        assignment = getattr(self.core, "axis_assignment", None)
        automatic = getattr(self.core, "auto_axis_assignment", None)
        if assignment is None or automatic is None or self.core.source_array is None:
            return False
        from bandscope.ui.axis_assignment_dialog import AxisAssignmentDialog

        manager = self.__dict__.get("source_manager")
        active = manager.active() if manager is not None else None
        dialog = AxisAssignmentDialog(
            assignment,
            automatic,
            self.core.coordinate_candidates,
            candidate_units=self.core.coordinate_candidate_units,
            automatic_candidates=self.core.original_coordinate_candidates,
            automatic_candidate_units=self.core.original_coordinate_candidate_units,
            fourth_axis_drag=getattr(active, "fourth_axis_drag", None),
            as_new_source=self._current_source_has_analysis(),
            parent=self,
        )
        calibration_requested = getattr(dialog, "calibration_requested", None)
        if calibration_requested is not None:
            calibration_requested.connect(
                lambda: self._open_momentum_calibration(dialog)
            )
        energy_calibration_requested = getattr(dialog, "energy_calibration_requested", None)
        if energy_calibration_requested is not None:
            energy_calibration_requested.connect(
                lambda: self._open_energy_calibration(dialog)
            )
        drawing_ratio_requested = getattr(dialog, "drawing_ratio_requested", None)
        if drawing_ratio_requested is not None:
            drawing_ratio_requested.connect(lambda: self._open_drawing_ratio(dialog))
        result = dialog.exec_()
        calibration_applied = getattr(
            dialog,
            "CALIBRATION_APPLIED",
            getattr(AxisAssignmentDialog, "CALIBRATION_APPLIED", QDialog.Accepted + 1),
        )
        if result == calibration_applied:
            return True
        if result != dialog.Accepted:
            return False
        try:
            updated = dialog.assignment()
        except (TypeError, ValueError) as exc:
            self._show_message("无法应用轴分配", str(exc), QMessageBox.Warning)
            return False
        settings = dialog.fourth_axis_drag()
        clear_calibration = dialog.calibration_clear_requested()
        settings_only = (
            dialog.fourth_axis_drag_changed()
            and not dialog.assignment_changed()
            and not clear_calibration
        )
        if not settings_only and not self.apply_axis_assignment(
            updated, restore_original_coordinates=clear_calibration
        ):
            return False
        self._sync_rotation_availability()
        return self.on_fourth_axis_settings_changed(settings.docking, settings.continuous_pan)

    def _open_drawing_ratio(self, axis_dialog):
        """打开绘制比例设置；确定后写入会话并刷新该源全部视图。"""

        from bandscope.ui.drawing_ratio_dialog import DrawingRatioDialog

        try:
            dialog = DrawingRatioDialog(
                self.core, self._active_drawing_ratio(), parent=axis_dialog
            )
        except (TypeError, ValueError) as exc:
            self._show_message("无法打开绘制比例", str(exc), QMessageBox.Warning)
            return False
        dialog.ratioCommitted.connect(self.on_drawing_ratio_changed)
        dialog.exec_()
        return True

    def _momentum_calibration_indices(self):
        shape = self.core.raw_data.shape
        energy_index = 0
        spec = self.left_workspace.current_spec()
        params = getattr(spec, "params", None) or {}
        slice_info = params.get("home_slice_info") or self.home_slice_info or {}
        if int(slice_info.get("axis", -1)) == 2:
            energy_index = int(slice_info.get("index", 0))
        elif int(params.get("slice_axis", -1)) == 2:
            energy_index = int(params.get("slice_index", 0))
        energy_index = max(0, min(energy_index, int(shape[2]) - 1))
        slider = getattr(getattr(self, "timeline_bar", None), "slider_time", None)
        scan_index = int(slider.value()) if slider is not None else 0
        if len(shape) > 3:
            scan_index = max(0, min(scan_index, int(shape[3]) - 1))
        else:
            scan_index = 0
        return energy_index, scan_index

    def _open_momentum_calibration(self, axis_dialog):
        from bandscope.ui.momentum_calibration_dialog import MomentumCalibrationDialog

        energy_index, scan_index = self._momentum_calibration_indices()
        calibration = MomentumCalibrationDialog(
            self.core,
            energy_index=energy_index,
            scan_index=scan_index,
            parent=axis_dialog,
        )
        applied = False

        def apply_requested(point_a, point_b, target_distance, unit):
            nonlocal applied
            try:
                candidate = self.core.copy_with_momentum_calibration(
                    point_a,
                    point_b,
                    target_distance,
                    unit=unit,
                    zero_point=getattr(calibration, "zero_point", None),
                )
                if candidate.raw_data.shape != self.core.raw_data.shape:
                    raise ValueError("定标后的数据维度发生变化。")
                self._install_momentum_calibration(candidate)
            except Exception as exc:  # Qt 槽不得让异常逃逸
                calibration.set_applied(False, str(exc))
                return False
            applied = True
            calibration.set_applied(True, "Kx / Ky 定标已应用。", core=self.core)
            return True

        def zero_apply_requested(zero_point):
            nonlocal applied
            try:
                candidate = self.core.copy_with_momentum_zero(zero_point)
                if candidate.raw_data.shape != self.core.raw_data.shape:
                    raise ValueError("零点标定后的数据维度发生变化。")
                self._install_momentum_calibration(candidate)
            except Exception as exc:  # Qt 槽不得让异常逃逸
                calibration.set_applied(False, str(exc))
                return False
            applied = True
            calibration.set_applied(
                True, "Kx / Ky 零点已应用，原有定标比例保持不变。", core=self.core
            )
            return True

        calibration.apply_requested.connect(apply_requested)
        calibration.zero_apply_requested.connect(zero_apply_requested)
        calibration.save_requested.connect(
            lambda: self._save_momentum_calibration(calibration)
        )
        try:
            calibration.exec_()
        finally:
            calibration.deleteLater()
        if applied:
            axis_dialog.done(axis_dialog.CALIBRATION_APPLIED)
        return applied

    def _open_energy_calibration(self, axis_dialog):
        from bandscope.ui.energy_calibration_dialog import EnergyCalibrationDialog

        _energy_index, scan_index = self._momentum_calibration_indices()
        calibration = EnergyCalibrationDialog(
            self.core,
            plane="XZ",
            normal_index=0,
            scan_index=scan_index,
            parent=axis_dialog,
        )
        applied = False

        def apply_requested(reference_index, second_index, target_spacing, unit):
            nonlocal applied
            try:
                candidate = self.core.copy_with_energy_calibration(
                    reference_index,
                    second_index,
                    target_spacing,
                    unit=unit,
                    zero_index=getattr(calibration, "zero_index", None),
                )
                if candidate.raw_data.shape != self.core.raw_data.shape:
                    raise ValueError("定标后的数据维度发生变化。")
                self._install_energy_calibration(candidate)
            except Exception as exc:  # Qt 槽不得让异常逃逸
                calibration.set_applied(False, str(exc))
                return False
            applied = True
            calibration.set_applied(True, "能量定标已应用。", core=self.core)
            return True

        def zero_apply_requested(zero_index):
            nonlocal applied
            try:
                candidate = self.core.copy_with_energy_zero(zero_index)
                if candidate.raw_data.shape != self.core.raw_data.shape:
                    raise ValueError("零点标定后的数据维度发生变化。")
                self._install_energy_calibration(candidate)
            except Exception as exc:  # Qt 槽不得让异常逃逸
                calibration.set_applied(False, str(exc))
                return False
            applied = True
            calibration.set_applied(
                True, "能量零点已应用，原有定标比例保持不变。", core=self.core
            )
            return True

        calibration.apply_requested.connect(apply_requested)
        calibration.zero_apply_requested.connect(zero_apply_requested)
        calibration.save_requested.connect(
            lambda: self._save_momentum_calibration(calibration)
        )
        try:
            calibration.exec_()
        finally:
            calibration.deleteLater()
        if applied:
            axis_dialog.done(axis_dialog.CALIBRATION_APPLIED)
        return applied

    def _remap_momentum_page_geometry(self, previous_core, candidate):
        import math

        def map_value(axis, value):
            logical = previous_core.physical_to_logical(axis, float(value), clamp=False)
            mapped = candidate.logical_to_physical(axis, logical, clamp=False)
            if not math.isfinite(mapped):
                raise ValueError("定标后的动量范围包含非有限值。")
            return mapped

        def map_pair(values, axis, low_key, up_key):
            if values.get(low_key) is not None:
                values[low_key] = map_value(axis, values[low_key])
            if values.get(up_key) is not None:
                values[up_key] = map_value(axis, values[up_key])
            if (
                values.get(low_key) is not None
                and values.get(up_key) is not None
                and values[low_key] > values[up_key]
            ):
                values[low_key], values[up_key] = values[up_key], values[low_key]

        undo = []
        for spec in self.left_workspace.page_specs.values():
            params = spec.params
            interval = params.get("axis_interval")
            if isinstance(interval, dict) and interval.get("axis_key") in ("X", "Y"):
                undo.append((params, "axis_interval", interval))
                updated = copy.deepcopy(interval)
                axis = interval["axis_key"]
                map_pair(updated, axis, "minimum", "maximum")
                map_pair(updated, axis, "low", "up")
                params["axis_interval"] = updated

            domain = params.get("axis_domain")
            axis_index = self._axis_index_for_interval(spec)
            if isinstance(domain, dict) and axis_index in (0, 1):
                undo.append((params, "axis_domain", domain))
                updated = copy.deepcopy(domain)
                map_pair(updated, "X" if axis_index == 0 else "Y", "minimum", "maximum")
                params["axis_domain"] = updated

            regions = params.get("crop_regions")
            if not regions:
                continue
            undo.append((params, "crop_regions", regions))
            updated_regions = copy.deepcopy(regions)
            for region in updated_regions:
                axes = list(region.get("axes") or ())
                bounds = list(region.get("bounds") or ())
                for axis_index, key in enumerate(axes):
                    bound_index = 2 * axis_index
                    if key not in ("X", "Y") or bound_index + 1 >= len(bounds):
                        continue
                    low = map_value(key, bounds[bound_index])
                    up = map_value(key, bounds[bound_index + 1])
                    bounds[bound_index] = min(low, up)
                    bounds[bound_index + 1] = max(low, up)
                region["bounds"] = bounds
            params["crop_regions"] = updated_regions
        return undo

    def _remap_energy_page_geometry(self, previous_core, candidate):
        import math

        def map_value(value):
            logical = previous_core.physical_to_logical("E", float(value), clamp=False)
            mapped = candidate.logical_to_physical("E", logical, clamp=False)
            if not math.isfinite(mapped):
                raise ValueError("定标后的能量范围包含非有限值。")
            return mapped

        def map_pair(values, low_key, up_key):
            if values.get(low_key) is not None:
                values[low_key] = map_value(values[low_key])
            if values.get(up_key) is not None:
                values[up_key] = map_value(values[up_key])
            if (
                values.get(low_key) is not None
                and values.get(up_key) is not None
                and values[low_key] > values[up_key]
            ):
                values[low_key], values[up_key] = values[up_key], values[low_key]

        undo = []
        for spec in self.left_workspace.page_specs.values():
            params = spec.params
            interval = params.get("axis_interval")
            if isinstance(interval, dict) and interval.get("axis_key") == "E":
                undo.append((params, "axis_interval", interval))
                updated = copy.deepcopy(interval)
                map_pair(updated, "minimum", "maximum")
                map_pair(updated, "low", "up")
                params["axis_interval"] = updated

            domain = params.get("axis_domain")
            if isinstance(domain, dict) and self._axis_index_for_interval(spec) == 2:
                undo.append((params, "axis_domain", domain))
                updated = copy.deepcopy(domain)
                map_pair(updated, "minimum", "maximum")
                params["axis_domain"] = updated

            regions = params.get("crop_regions")
            if not regions:
                continue
            undo.append((params, "crop_regions", regions))
            updated_regions = copy.deepcopy(regions)
            for region in updated_regions:
                axes = list(region.get("axes") or ())
                bounds = list(region.get("bounds") or ())
                for axis_index, key in enumerate(axes):
                    bound_index = 2 * axis_index
                    if key != "E" or bound_index + 1 >= len(bounds):
                        continue
                    low = map_value(bounds[bound_index])
                    up = map_value(bounds[bound_index + 1])
                    bounds[bound_index] = min(low, up)
                    bounds[bound_index + 1] = max(low, up)
                region["bounds"] = bounds
            params["crop_regions"] = updated_regions
        return undo

    def _install_momentum_calibration(self, candidate):
        manager = self.__dict__.get("source_manager")
        active = manager.active() if manager is not None else None
        if active is None:
            raise RuntimeError("当前没有可定标的数据源。")
        previous_core = self.core
        previous_state = self._store_active_session().state
        geometry_undo = []
        try:
            self._invalidate_pending_tasks()
            self._clear_interaction_objects()
            geometry_undo = self._remap_momentum_page_geometry(previous_core, candidate)
            self.core = candidate
            self.original_raw_data = candidate.raw_data
            self.base_raw_data = candidate.raw_data
            self.original_coords = self._clone_coords(candidate.coords)
            self.base_coords = self._clone_coords(candidate.coords)
            self.axis_space = None
            self.axis_interval = None
            self._axis_prefix_cache = None
            self._second_derivative_volume_cache = None
            self._rotation_cache.clear()
            self._computed_volume_cache.clear()
            self.backend_manager.clear_caches()
            self._last_ui_transfer_signature = None
            self._render_exact_ready = True
            self._activate_current_session()
            self._sync_source_switcher()
            active.state = self._capture_source_state()
        except Exception:
            for params, key, value in reversed(geometry_undo):
                params[key] = value
            active.state = previous_state
            self._install_source_state(previous_state)
            self._activate_current_session()
            raise

    def _install_energy_calibration(self, candidate):
        manager = self.__dict__.get("source_manager")
        active = manager.active() if manager is not None else None
        if active is None:
            raise RuntimeError("当前没有可定标的数据源。")
        previous_core = self.core
        previous_state = self._store_active_session().state
        geometry_undo = []
        try:
            self._invalidate_pending_tasks()
            self._clear_interaction_objects()
            geometry_undo = self._remap_energy_page_geometry(previous_core, candidate)
            self.core = candidate
            self.original_raw_data = candidate.raw_data
            self.base_raw_data = candidate.raw_data
            self.original_coords = self._clone_coords(candidate.coords)
            self.base_coords = self._clone_coords(candidate.coords)
            self.axis_space = None
            self.axis_interval = None
            self._axis_prefix_cache = None
            self._second_derivative_volume_cache = None
            self._rotation_cache.clear()
            self._computed_volume_cache.clear()
            self.backend_manager.clear_caches()
            self._last_ui_transfer_signature = None
            self._render_exact_ready = True
            self._activate_current_session()
            self._sync_source_switcher()
            active.state = self._capture_source_state()
        except Exception:
            for params, key, value in reversed(geometry_undo):
                params[key] = value
            active.state = previous_state
            self._install_source_state(previous_state)
            self._activate_current_session()
            raise

    def _save_momentum_calibration(self, calibration):
        from bandscope.exporting.calibrated_source import save_calibrated_source
        from bandscope.ui.file_dialogs import RememberingFileDialog

        stem = str(getattr(self, "loaded_npz_stem", "") or "data")
        app = QApplication.instance()
        busy_cursor = False
        try:
            path, selected_filter = RememberingFileDialog.getSaveFileName(
                calibration,
                "保存定标后的完整数据体",
                f"{stem}_calibrated.npz",
                "NumPy Files (*.npz);;MATLAB Files (*.mat)",
            )
            if not path:
                return False
            path = self._sanitize_save_path(path, selected_filter)
            if app is not None:
                app.setOverrideCursor(Qt.WaitCursor)
                busy_cursor = True
            save_calibrated_source(path, self.core)
        except Exception as exc:  # 保存失败不影响已应用的工作区
            calibration.set_saved(False, str(exc))
            return False
        finally:
            if busy_cursor:
                app.restoreOverrideCursor()
        calibration.set_saved(True, f"已保存：{path}")
        return True

    def apply_axis_assignment(
        self, assignment, *, as_new_source=None, restore_original_coordinates=False
    ):
        try:
            candidate = self.core.copy_with_assignment(
                assignment, restore_original_coordinates=restore_original_coordinates
            )
        except (TypeError, ValueError, AttributeError) as exc:
            self._show_message("无法应用轴分配", str(exc), QMessageBox.Warning)
            return False
        manager = self.__dict__.get("source_manager")
        active = manager.active() if manager is not None else None
        if active is None:
            return False
        create_new = self._current_source_has_analysis() if as_new_source is None else bool(as_new_source)
        if create_new:
            previous_id = self._begin_source_transaction()
            try:
                self._prepare_new_source_state(
                    candidate, candidate.raw_data.shape, active.primary_path
                )
                self._commit_source_transaction(
                    previous_id,
                    entry_kind=active.entry_kind,
                    entry_path=active.entry_path,
                    primary_path=active.primary_path,
                    alias=active.alias,
                    reset_camera=True,
                )
            except Exception as exc:
                self._abort_source_transaction(previous_id)
                self._show_message("无法应用轴分配", str(exc), QMessageBox.Warning)
                return False
            return True

        previous_state = self._store_active_session().state
        previous_page_ids = list(active.page_ids)
        previous_home_id = active.home_page_id
        previous_target_id = active.target_page_id
        try:
            self._invalidate_pending_tasks()
            self._clear_interaction_objects()
            self._prepare_new_source_state(
                candidate, candidate.raw_data.shape, active.primary_path
            )
            self._sync_source_home_title(active)
            for page_id in previous_page_ids:
                if page_id not in self._local_workspace_page_ids():
                    manager.unregister_page(page_id)
            active.state = self._capture_source_state()
            active.home_page_id = self.left_workspace.home_page_id
            active.target_page_id = self.left_workspace.current_page_id
            manager.register_pages(
                active.session_id,
                self._local_workspace_page_ids(),
                home_page_id=active.home_page_id,
            )
            self._activate_current_session()
            self._sync_source_switcher()
        except Exception as exc:
            for page_id in list(active.page_ids):
                manager.unregister_page(page_id)
            active.state = previous_state
            active.home_page_id = previous_home_id
            active.target_page_id = previous_target_id
            manager.register_pages(
                active.session_id, previous_page_ids, home_page_id=previous_home_id
            )
            self._install_source_state(previous_state)
            self._activate_current_session()
            self._show_message("无法应用轴分配", str(exc), QMessageBox.Warning)
            return False
        return True

    def open_npz_source(self, entry_path, target_path, *, activate=True) -> bool:
        """准备并把一份 NPZ（或已转换的 MAT）登记为新数据源。"""
        core = AnalyzerCore()
        success, info = core.load_npz(str(target_path))
        if not success:
            self._show_message("数据加载失败", f"无法加载文件：\n{info}", QMessageBox.Critical)
            return False
        entry_kind = ENTRY_MAT if str(entry_path).lower().endswith(".mat") else ENTRY_NPZ
        previous_id = self._begin_source_transaction()
        transient = None
        if not activate:
            transient = {
                name: self.__dict__.get(name, _MISSING)
                for name in ("_pending_volume_intro", "_pending_default_camera",
                             "_pending_volume_transition", "_last_3d_spec")
            }
        try:
            self._prepare_new_source_state(core, info, target_path)
            if activate:
                # 只有真正加载文件才播放入场效果；轴重设与复现恢复不算“新数据”。
                self._pending_volume_intro = True
                self._commit_source_transaction(
                    previous_id,
                    entry_kind=entry_kind,
                    entry_path=str(entry_path),
                    primary_path=str(target_path),
                    reset_camera=True,
                )
            else:
                self._commit_inactive_source_transaction(
                    previous_id,
                    entry_kind=entry_kind,
                    entry_path=str(entry_path),
                    primary_path=str(target_path),
                )
        except Exception:
            # 提交失败：入场标志不能留给旧数据，否则下一次三维渲染会对着旧数据播放。
            if activate:
                self._pending_volume_intro = False
            self._abort_source_transaction(previous_id)
            raise
        finally:
            if transient is not None:
                for name, value in transient.items():
                    if value is _MISSING:
                        self.__dict__.pop(name, None)
                    else:
                        self.__dict__[name] = value
        return True

    def open_npz_source_inactive(self, entry_path, target_path) -> bool:
        """准备并把一份 NPZ 登记为新数据源，但不切换活动源与当前显示页。"""
        return self.open_npz_source(entry_path, target_path, activate=False)

    def _prepare_new_source_state(self, core, info, target_path):
        """把一个新源初始化成"刚加载数据"的独立状态（旧源已摘出）。"""
        # 待播过渡与「上一页」都属于旧源：换源时一并清掉。
        self._pending_volume_transition = None
        self._last_3d_spec = None
        self.core = core
        home = self._build_home_page()
        self.left_workspace.replace_pages([home], home.page_id, home.page_id)
        self.active_page_spec = home
        self.last_visual_page_id = home.page_id
        self._prime_loaded_data_state(target_path)
        self._restore_initial_controls_after_load()
        self._refresh_core_display_state()
        # 新源没有历史面板记录：回到插件默认值，不继承上一份数据的峰位。
        session = self._plugin_session()
        if session is not None:
            session.reset_panel_state()
        self._configure_loaded_time_controls(info)
        self._reset_workspace_after_load()
        home = self.left_workspace.home_spec()
        if home is not None:
            self._ensure_page_display_state(home)
            self._restore_enhancement_style()
            home.params["control_state"] = self._capture_control_state()
            self._persist_home_page_state(home)
        self._rebalance_scope_cache_budgets()

    def _build_home_page(
        self, *, title="原始视图", params=None, closeable=True
    ) -> AnalysisPageSpec:
        home = AnalysisPageSpec(
            page_id=self._make_page_id(),
            title=title,
            page_kind="home",
            source_module="system",
            closeable=closeable,
            data_scope_id=self.FULL_SCOPE_ID,
        )
        if params:
            home.params.update(params)
        self._ensure_page_display_state(home)
        return home

    def _prime_loaded_data_state(self, target_path):
        """把当前（新源）窗口状态切到"刚加载一份数据"的初始值。"""
        self._restored_publication = {}
        self._restored_recipe_views = {}
        self._recipe_scene_pending = set()
        self._recipe_derived_results = {}
        self._recipe_origins = {}
        self._recipe_origin_errors = {}
        self._reset_enhancement_for_new_data()
        self.loaded_npz_stem = self._path_stem(target_path)
        canonical, original, base = self._canonical_data_aliases(self.core.raw_data)
        self.core.raw_data = canonical
        self.original_raw_data = original
        self.original_coords = self._clone_coords()
        self.base_raw_data = base
        self.base_coords = self._clone_coords(self.original_coords)
        self.refresh_coordinator.cancel_page(self._global_denoise_page_id())
        self.global_denoise_methods = []
        self.shared_denoised_raw_data = None
        self.shared_denoise_signature = self._denoise_signature([])
        self.shared_denoise_version += 1
        self._initialize_data_scopes()
        self._pending_denoise_methods = None
        self._pending_denoise_signature = None
        self._pending_denoise_scope_id = None
        self._pending_scope_denoise_keys = set()
        self._pending_roi_scope_id = None
        self._rotation_cache.clear()
        self._computed_volume_cache.clear()
        self.backend_manager.clear_caches()
        if hasattr(self, "volume_session"):
            self.volume_session.clear(render=False)
        self._second_derivative_volume_cache = None
        self._axis_prefix_cache = None
        self.rotation_angle = 0.0
        self._rendered_rotation_angle = 0.0
        self._saved_3d_camera_position = None
        self._camera_e_flip_applied = False
        self.clip_ranges = None
        self.home_slice_info = None
        self._last_compute_backend = self.backend_manager.selected_backend_name()
        self._render_exact_ready = True
        self.axis_title_state = AxisTitleState()
        controller = getattr(self, "axis_title_controller", None)
        if controller is not None:
            controller.state = self.axis_title_state
        self._enhancement_cache = None
        self._enhancement_roi_data_cache = {}
        self._enhancement_roi_result = None
        from bandscope.rendering.render_core import VisualEngine

        VisualEngine._locked_data_range = None

    @staticmethod
    def _path_stem(path):
        from pathlib import Path

        return Path(str(path)).stem

    # ------------------------------------------------------------------
    # 关闭
    # ------------------------------------------------------------------
    def close_source(self, session_id=None) -> bool:
        """根视图删除入口：关掉整份数据（含全部派生页与关联任务）。"""
        manager = self.__dict__.get("source_manager")
        if manager is None:
            return False
        session_id = session_id or manager.active_id
        session = manager.get(session_id)
        if session is None or manager.is_closing(session_id):
            return False

        is_active = manager.is_active(session_id)
        manager.mark_closing(session_id)
        try:
            for grant in list(self.__dict__.get("_analysis_grants", ())):
                if session_id in grant.sources:
                    grant.revoke()
            agent = self.__dict__.get("agent_dialog")
            if agent is not None and session_id in agent.sources:
                agent._toggle_source(session_id, False)
            # 先驱逐只属于它的缓存，此时会话对象还在管理器里。
            self._drop_session_cache_entries(session_id)
            if is_active:
                self._finish_rotation_interaction()
                self._invalidate_pending_tasks()
                self._clear_interaction_objects()
                self._store_active_session()
                self.left_workspace.detach_all_pages()
                self._remove_session_group_pages(session)
                self._reset_working_state()
            else:
                self._remove_session_group_pages(session)
                self._purge_session_pages(session)
            manager.close(session_id)
            self._rebalance_scope_cache_budgets()
            self._sync_source_switcher()
            if is_active:
                if manager.active_id is not None:
                    self._install_source_state(manager.active().state)
                    self._activate_current_session()
                else:
                    self._reset_empty_workspace()
            elif manager.active_id is not None:
                # 关闭非活动源不该打断当前查看的数据：只刷新状态栏与切换器。
                self._update_statusbar()
                self._update_export_button_states()
        finally:
            manager.unmark_closing(session_id)
        return True

    def _purge_session_pages(self, session):
        """非活动源关闭：页面不在工作区里，逐页直接清理关联资源。"""
        for page_id in list(session.page_ids):
            self._forget_page_resources(page_id)

    def _forget_page_resources(self, page_id):
        """清理单页的全局引用（与 ``on_result_page_closed`` 共用）。"""
        from bandscope.exporting.curve_presentation import publication_session

        publication_session(self).forget_page(page_id)
        dialog = self.__dict__.get("_publication_dialog")
        if dialog is not None:
            dialog.forget_page(page_id)
        blender_dialog = self.__dict__.get("_blender_project_dialog")
        if blender_dialog is not None:
            blender_dialog.export_panel.refresh_pages()
        for name in ("crop_controller", "selection_controller"):
            controller = self.__dict__.get(name)
            if controller is not None:
                controller.remove_page(page_id)
        self.refresh_coordinator.cancel_page(page_id)
        session = self._plugin_session()
        if session is not None:
            session.cancel_page_analysis(page_id)
            session.invalidate_derived_page(page_id)
        self._clear_axis_prefix_cache(page_id)
        self._axis_titles().forget_page(page_id)
        self._computed_volume_cache.clear()
        self._rotation_cache.clear()
        self._second_derivative_volume_cache = None

    def _reset_working_state(self):
        """清掉"上一份数据"遗留的窗口级临时状态（不动任何会话的内容）。"""
        self.active_page_spec = None
        self.last_visual_page_id = None
        self.current_render_context = None
        self._enhancement_cache = None
        self._enhancement_roi_data_cache = {}
        self._enhancement_roi_result = None
        from bandscope.rendering.render_core import VisualEngine

        VisualEngine._locked_data_range = None

    def _reset_empty_workspace(self):
        """最后一份数据关闭后回到未加载界面。"""
        self._source_pending_id = None
        self._pending_default_camera = False
        self._pending_volume_intro = False
        self._pending_volume_transition = None
        self._last_3d_spec = None
        self._reset_working_state()
        workspace = self.left_workspace
        if workspace.page_specs:
            workspace.detach_all_pages()

        self._syncing_controls = True
        try:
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
            self.shared_denoise_version += 1
            self.data_scopes = {}
            self._scope_generation = 0
            self._scope_committed_signatures = {}
            self._pending_denoise_methods = None
            self._pending_denoise_signature = None
            self._pending_denoise_scope_id = None
            self._pending_scope_denoise_keys = set()
            self._pending_roi_scope_id = None
            self._rotation_cache.clear()
            self._computed_volume_cache.clear()
            self.backend_manager.clear_caches()
            self._axis_prefix_cache = None
            self._second_derivative_volume_cache = None
            self.axis_space = None
            self.axis_interval = None
            self.time_space = None
            self.time_interval = None
            self.loaded_npz_stem = "data"
            self._restored_publication = {}
            self._restored_recipe_views = {}
            self._recipe_scene_pending = set()
            self._recipe_derived_results = {}
            self._recipe_origins = {}
            self._recipe_origin_errors = {}
            self.axis_title_state = AxisTitleState()
            controller = getattr(self, "axis_title_controller", None)
            if controller is not None:
                controller.state = self.axis_title_state
            self._saved_3d_camera_position = None
            self._camera_e_flip_applied = False
            self._render_exact_ready = True
            self._restore_initial_controls_after_load()
        finally:
            self._syncing_controls = False

        # 未加载界面仍保留一个不可删除的占位根页面（与启动时一致）。
        home = self._build_home_page(closeable=False)
        workspace.replace_pages([home], home.page_id, home.page_id)
        self.active_page_spec = home
        self.last_visual_page_id = home.page_id
        home.params["control_state"] = self._capture_control_state()
        self._bind_axis_interval(home, animate=False)
        self._bind_time_interval(home, animate=False)
        self._configure_time_controls()
        stack = getattr(self, "left_display_stack", None)
        if stack is not None:
            stack.setCurrentIndex(0)
        session = getattr(self, "volume_session", None)
        if session is not None:
            session.clear(render=False)
        self._clear_interactive_box()
        from bandscope.rendering.render_core import VisualEngine

        VisualEngine.clear_2d_colorbar(self.ax_2d)
        self.ax_2d.clear()
        self.canvas_2d.draw()
        self._set_camera_view_visible(False)
        self._update_statusbar()
        self._update_export_button_states()
        self.global_refresh()

    # ------------------------------------------------------------------
    # 切换器与别名
    # ------------------------------------------------------------------
    def _sync_source_switcher(self):
        bar = self.__dict__.get("source_switcher_bar")
        if bar is None:
            return
        manager = self.__dict__.get("source_manager")
        if manager is None:
            bar.apply_sources([], None)
            badge = self.__dict__.get("single_source_badge")
            if badge is not None:
                badge.hide()
            return
        bar.apply_sources(manager.source_items(), manager.active_id)
        session = manager.active()
        badge = self.__dict__.get("single_source_badge")
        if badge is not None:
            show_badge = session is not None and len(manager) == 1
            badge.setVisible(show_badge)
            if show_badge:
                alias = str(session.alias)
                badge.setText(
                    badge.fontMetrics().elidedText(alias, Qt.ElideMiddle, 164)
                )
                badge.setToolTip(alias)
        if session is not None:
            # 提示区分入口文件（用户点开的那个）和实际主 NPZ。
            lines = [session.alias, f"入口文件：{session.entry_path}"]
            if session.primary_path and session.primary_path != session.entry_path:
                lines.append(f"主数据：{session.primary_path}")
            lines.append(f"共 {len(manager)} 份数据，可在下拉框改名（Enter 提交，Esc 撤销）")
            bar.switcher.setToolTip("\n".join(lines))
        else:
            bar.switcher.setToolTip("已加载的数据源")

    def _sync_source_home_title(self, session):
        """同步根页面显示名；非活动源直接更新其保存的工作区状态。"""
        if session is None:
            return
        manager = self.__dict__.get("source_manager")
        if manager is not None and manager.is_active(session.session_id):
            workspace = self.left_workspace
            home = workspace.home_spec()
            if home is not None:
                home.auto_title = session.alias
                workspace.set_page_title(home.page_id, session.alias, auto=True)
            return
        workspace = self._session_workspace_state(session)
        home = self._session_page_by_id(
            session, session.home_page_id or workspace.get("home")
        )
        if home is not None:
            home.title = session.alias
            home.auto_title = session.alias
            home.title_overridden = False

    def _commit_source_alias(self, session_id, alias):
        manager = self.__dict__.get("source_manager")
        if manager is None:
            return
        final_alias = manager.set_alias(session_id, alias)
        session = manager.get(session_id)
        if session is not None and final_alias:
            session.state.setdefault("alias", final_alias)
            self._sync_source_home_title(session)
        self._sync_source_switcher()
        self._update_statusbar()

    # ------------------------------------------------------------------
    # 页面归属
    # ------------------------------------------------------------------
    def _local_workspace_page_ids(self):
        return [
            page_id
            for page_id, spec in self.left_workspace.page_specs.items()
            if spec.group_id is None
        ]

    def _remove_session_group_pages(self, session):
        group_pages = self.left_workspace._group_page_specs()
        page_ids = [page_id for page_id in session.page_ids if page_id in group_pages]
        if page_ids:
            self.left_workspace.delete_pages(page_ids)

    def _on_group_page_activation_requested(self, page_id):
        workspace = self.left_workspace
        if page_id not in workspace.page_specs:
            return
        manager = self.__dict__.get("source_manager")
        owner = manager.owner_of(page_id) if manager is not None else None
        if owner is None or manager.is_active(owner):
            workspace.activate_page(page_id)
            return
        session = manager.get(owner)
        if session is None or manager.is_closing(owner):
            return
        # 安装目标会话时直接选中全局副本，避免先恢复另一页再刷新第二次。
        session.state.setdefault("workspace", {})["current"] = page_id
        session.target_page_id = page_id
        self.activate_source(owner)

    def _on_source_close_requested(self, page_id):
        """删除左侧根页面：按页面归属找到会话并关闭整份数据。"""
        manager = self.__dict__.get("source_manager")
        if manager is None:
            return False
        owner = manager.owner_of(page_id) or manager.active_id
        return self.close_source(owner)

    def _register_page_with_session(self, page_id):
        manager = self.__dict__.get("source_manager")
        if manager is None or manager.active_id is None:
            return
        manager.register_page(manager.active_id, page_id)
        session = manager.active()
        # 后台静默加页（不切当前页）只登记归属，不把切回时的目标页改成它。
        if session is not None and self.__dict__.get(
            "_register_page_keeps_target", True
        ):
            session.target_page_id = page_id

    def _add_page_inactive_to_active_session(self, spec):
        """把结果页静默登记进当前活动源：登记归属，但不改变切回时的目标页。"""
        self.__dict__["_register_page_keeps_target"] = False
        try:
            return self.left_workspace.add_page_inactive(spec)
        finally:
            self.__dict__.pop("_register_page_keeps_target", None)

    # ------------------------------------------------------------------
    # 非活动会话的页面登记（后台分析完成时用）
    # ------------------------------------------------------------------
    def _session_workspace_state(self, session):
        return (session.state or {}).get("workspace") or {}

    def _session_page_specs(self, session):
        return list(self._session_workspace_state(session).get("pages") or ())

    def _session_page_by_id(self, session, page_id):
        for spec in self._session_page_specs(session):
            if spec.page_id == page_id:
                return spec
        return None

    def _session_denoise_generation(self, session):
        """某个会话当前的处理代次；活动源读窗口，非活动源读它保存的状态。"""
        manager = self.__dict__.get("source_manager")
        if session is None:
            return None
        if manager is not None and manager.is_active(session.session_id):
            return int(self.__dict__.get("shared_denoise_version", 0) or 0)
        state = session.state or {}
        if not state:
            return 0
        return int(state.get("shared_denoise_version") or 0)

    def _add_page_to_session(
        self,
        session,
        *,
        title,
        page_kind,
        source_module,
        source_page_id,
        source_title=None,
        data_scope_id=None,
        params=None,
    ):
        """把后台结果登记回它所属的（可能非活动的）数据源，不抢焦点。"""
        manager = self.__dict__.get("source_manager")
        workspace = self._session_workspace_state(session)
        if manager is None or not workspace:
            return None
        pages = workspace.setdefault("pages", [])
        final_title = unique_title_among({str(spec.title) for spec in pages}, title)
        spec = AnalysisPageSpec(
            page_id=self._make_page_id(),
            title=final_title,
            page_kind=str(page_kind),
            source_module=str(source_module),
            source_page_id=source_page_id,
            source_title=source_title,
            data_scope_id=str(data_scope_id or self.FULL_SCOPE_ID),
            params=dict(params or {}),
        )
        spec.auto_title = final_title
        source = next((item for item in pages if item.page_id == source_page_id), None)
        control_state = copy.deepcopy(
            (source.params if source is not None else {}).get("control_state")
        )
        if control_state:
            # 结果页沿用来源页当时的控件状态，而不是当前活动源的控件状态。
            spec.params.setdefault("control_state", control_state)
        source_params = source.params if source is not None else {}
        if "local_enhancement" in source_params:
            spec.params["local_enhancement"] = copy.deepcopy(source_params["local_enhancement"])
        if "local_enhancement" in spec.params:
            from bandscope.core.local_enhancement import defer_range_locks

            defer_range_locks(spec.params["local_enhancement"])
        pages.append(spec)
        order = workspace.setdefault("order", [])
        if spec.page_id != workspace.get("home"):
            order.append(spec.page_id)
        manager.register_page(session.session_id, spec.page_id)
        return spec

    def _session_for_page(self, page_id):
        manager = self.__dict__.get("source_manager")
        if manager is None:
            return None
        return manager.session_for_page(page_id)
