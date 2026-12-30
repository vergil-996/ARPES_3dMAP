"""Plugin entry for ``builtin.data``: registers ``core.data`` and ``core.compute``."""
from __future__ import annotations

from typing import Any, Dict, Mapping, Optional

from bandscope.builtin.data.compute_service import (
    EVENT_COMPUTE_BACKEND_CHANGED,
    LocalComputeService,
)
from bandscope.builtin.data.service import DataService
from bandscope.contracts.data import SourceReceipt
from bandscope.contracts.plugin import BandScopePlugin, PluginContext
from bandscope.contracts.services import (
    CORE_CANVAS,
    CORE_COMPUTE,
    CORE_DATA,
    CORE_SHELL,
    CORE_WORKSPACE,
    EVENT_DATA_SOURCE_LOADED,
    EVENT_DATA_SOURCE_UNLOADED,
    EVENT_KERNEL_PLUGIN_ACTIVATED,
    EVENT_KERNEL_PLUGIN_RELOADED,
    EVENT_WORKSPACE_PAGE_CREATED,
    EVENT_WORKSPACE_PAGE_DELETED,
    EVENT_WORKSPACE_PAGE_UPDATED,
    EVENT_WORKSPACE_SOURCE_CHANGED,
    EVENT_WORKSPACE_VIEW_CLOSED,
    EVENT_WORKSPACE_VIEW_OPENED,
    EXT_PAGE_TYPES,
    EXT_SETTINGS_PAGES,
    EXT_SOURCE_TRANSFORMS,
    SERVICE_CONTRACT_VERSION,
)
from bandscope.contracts.ui import SettingsPageSpec

PLUGIN_ID = "builtin.data"
PLUGIN_VERSION = "2.0.0"

#: 通用设置页（计算后端）：page_id 与 builtin/data/plugin.json 声明一致。
SETTINGS_PAGE_ID = "builtin.data:settings"


def create_data_settings_page(parent, ctx):
    """设置页工厂：只经贡献方 ctx 取核心计算服务与插件设置存储。"""
    from .settings_page import DataSettingsPage

    compute = None
    try:
        compute = ctx.get_service(CORE_COMPUTE, required=False)
    except Exception:
        compute = None
    settings_store = None
    try:
        settings_store = ctx.settings_store()
    except Exception:
        settings_store = None
    return DataSettingsPage(parent, compute=compute, settings_store=settings_store)

#: 经外壳命令表暴露的「加载数据源」命令（§8 第 36 条）：
#: ``load_source`` 不是冻结契约方法，插件与 Agent 只能经契约方法 ``shell.execute_command`` 调用。
COMMAND_LOAD_SOURCE = "builtin.data.load_source"
COMMAND_OPEN_AXIS_DIALOG = "builtin.data.open_axis_dialog"
COMMAND_APPLY_CALIBRATION = "builtin.data.apply_calibration"
#: 持久化新源事务回滚与复现绘制比例恢复所需的公开命令。
COMMAND_UNLOAD_SOURCE = "builtin.data.unload_source"
COMMAND_SET_DRAWING_RATIO = "builtin.data.set_drawing_ratio"


class DataComputePlugin(BandScopePlugin):
    """Bundled provider for ``core.data`` and ``core.compute``.

    Owns the :class:`DataService` and :class:`LocalComputeService` instances created
    in :meth:`activate`.  On activation failure both are closed before the error
    propagates (zero half-residue); on :meth:`deactivate` all background tasks are
    cancelled, all sources and temporary MAT files are released and both services
    reject further work.
    """

    def __init__(
        self,
        *,
        derived_root: Optional[Any] = None,
        backend_mode: str = "Auto",
        workspace_provider: Optional[Any] = None,
    ) -> None:
        self._fixed_derived_root = derived_root
        self._fixed_backend_mode = str(backend_mode or "Auto")
        self._fixed_workspace_provider = workspace_provider
        self._ctx: Optional[PluginContext] = None
        self._data: Optional[DataService] = None
        self._compute: Optional[LocalComputeService] = None
        self._ui_controller: Optional[Any] = None
        self._ui_token: str = ""
        self._state = {
            "schema_version": 1,
            "backend_mode": self._fixed_backend_mode,
        }

    @property
    def data_service(self) -> Optional[DataService]:
        return self._data

    @property
    def compute_service(self) -> Optional[LocalComputeService]:
        return self._compute

    @property
    def ui_controller(self) -> Optional[Any]:
        return self._ui_controller

    def activate(self, ctx: PluginContext) -> None:
        settings = ctx.settings_store()
        storage = ctx.get_service("kernel.storage_paths", required=False)
        derived_root = self._fixed_derived_root
        if derived_root is None:
            configured = settings.get("derived_root")
            derived_root = configured if isinstance(configured, str) and configured.strip() else None
        mode = settings.get("backend_mode", self._fixed_backend_mode)
        if not isinstance(mode, str) or mode not in ("Auto", "CPU", "NVIDIA GPU"):
            mode = self._fixed_backend_mode

        compute = LocalComputeService(backend_mode=mode, logger=ctx.logger)
        workspace_provider = self._fixed_workspace_provider
        if workspace_provider is None:
            workspace_provider = lambda: ctx.get_service(CORE_WORKSPACE, required=False)
        def _execute_plugin_command(command_id: str, **kwargs: Any) -> Any:
            try:
                shell = ctx.get_service(CORE_SHELL, required=False)
            except Exception:
                return None
            if shell is None:
                return None
            return shell.execute_command(str(command_id), **kwargs)

        data = DataService(
            compute=compute,
            logger=ctx.logger,
            derived_root=derived_root,
            storage=storage,
            workspace_provider=workspace_provider,
            event_publisher=ctx.publish,
            transforms_provider=lambda: ctx.contributions(EXT_SOURCE_TRANSFORMS),
            page_types_provider=lambda: ctx.contributions(EXT_PAGE_TYPES),
            data_proxy=lambda: ctx.get_service(CORE_DATA),
            command_executor=_execute_plugin_command,
        )
        data.register_readers_with_kernel(ctx)
        compute.set_generation_checker(data.is_generation_current)
        compute.set_backend_change_listener(self._on_backend_changed)
        try:
            restored_drag = settings.get("fourth_axis_drag")
            if isinstance(restored_drag, Mapping):
                data.restore_fourth_axis_drag(restored_drag)
        except Exception:
            pass
        try:
            ctx.register_service(CORE_DATA, data, version=SERVICE_CONTRACT_VERSION)
            ctx.register_service(CORE_COMPUTE, compute, version=SERVICE_CONTRACT_VERSION)
            ctx.subscribe(EVENT_WORKSPACE_VIEW_OPENED, data._on_workspace_view_opened)
            ctx.subscribe(EVENT_WORKSPACE_VIEW_CLOSED, data._on_workspace_view_closed)
            ctx.subscribe(EVENT_WORKSPACE_PAGE_CREATED, data._on_workspace_page_created)
            ctx.subscribe(EVENT_WORKSPACE_PAGE_DELETED, data._on_workspace_page_deleted)
            ctx.subscribe(EVENT_WORKSPACE_SOURCE_CHANGED, data._on_workspace_source_changed)
            ctx.contribute(
                EXT_SETTINGS_PAGES,
                SettingsPageSpec(
                    page_id=SETTINGS_PAGE_ID,
                    title="数据与计算",
                    category="anchor:settings.general",
                    factory=create_data_settings_page,
                    order=10.0,
                ),
            )
        except Exception:
            compute.close()
            data.close()
            raise
        self._ctx = ctx
        self._data = data
        self._compute = compute
        self._state = {
            "schema_version": 1,
            "backend_mode": str(compute.backend_mode()),
        }
        # 命令注册失败不得影响服务注册：外壳缺失时由内核生命周期事件补注册。
        self._ensure_load_command()
        try:
            ctx.subscribe(EVENT_KERNEL_PLUGIN_ACTIVATED, self._on_kernel_plugin_event)
            ctx.subscribe(EVENT_KERNEL_PLUGIN_RELOADED, self._on_kernel_plugin_event)
        except Exception:
            pass
        # 界面层失败不得影响 core.data / core.compute 服务注册。
        self._install_ui(ctx, data)

    def _install_ui(self, ctx: PluginContext, data: DataService) -> None:
        """注册数据源界面层：顶栏打开数据、切换器、轴分配与绘制比例入口。"""
        try:
            from bandscope.builtin.data import ui_bridge
            from bandscope.builtin.data.ui_controller import DataUiController
            from bandscope.contracts.services import EXT_UI_SLOTS

            controller = DataUiController(
                data,
                workspace_provider=lambda: ctx.get_service(CORE_WORKSPACE, required=False),
                shell_provider=lambda: ctx.get_service(CORE_SHELL, required=False),
                canvas_provider=lambda: ctx.get_service(CORE_CANVAS, required=False),
                settings_store_provider=lambda: ctx.settings_store(),
                display_state_provider=lambda: ctx.get_service(
                    "builtin.display_controls.state", required=False
                ),
                plugin_id=PLUGIN_ID,
            )
            token = str(getattr(ctx, "instance_token", "") or "")
            ui_bridge.register_controller(token, controller)
            self._ui_controller = controller
            self._ui_token = token
            for contribution in ui_bridge.build_slot_contributions():
                ctx.contribute(EXT_UI_SLOTS, contribution)
            ctx.subscribe(EVENT_DATA_SOURCE_LOADED, controller._on_data_source_loaded_event)
            ctx.subscribe(EVENT_DATA_SOURCE_UNLOADED, controller._on_data_source_unloaded_event)
            ctx.subscribe(EVENT_WORKSPACE_SOURCE_CHANGED, controller._on_workspace_source_changed_event)
            ctx.subscribe(EVENT_WORKSPACE_PAGE_UPDATED, controller._on_ratio_page_updated)
            ctx.subscribe(EVENT_WORKSPACE_PAGE_DELETED, controller._on_ratio_page_deleted)
        except Exception:
            try:
                ctx.logger.exception("注册数据插件界面贡献失败")
            except Exception:
                pass

    def _teardown_ui(self) -> None:
        controller = self._ui_controller
        token = self._ui_token
        self._ui_controller = None
        self._ui_token = ""
        if controller is not None:
            try:
                controller.close()
            except Exception:
                pass
        if token:
            try:
                from bandscope.builtin.data import ui_bridge

                ui_bridge.unregister_controller(token)
            except Exception:
                pass

    def _on_kernel_plugin_event(self, _payload: Any = None) -> None:
        self._ensure_load_command()

    # -- 计算后端切换通知 -------------------------------------------------

    def _on_backend_changed(self, info: Mapping[str, Any]) -> None:
        ctx = self._ctx
        if ctx is None or not isinstance(info, Mapping):
            return
        active = str(info.get("active_backend") or "")
        payload = {
            "mode": str(info.get("mode") or ""),
            "previous_mode": str(info.get("previous_mode") or ""),
            "active_backend": active,
            "previous_active_backend": str(info.get("previous_active_backend") or ""),
            "gpu_display": bool(info.get("gpu_display", False)),
            "status_text": str(info.get("status_text") or f"后端计算：{active}"),
        }
        try:
            ctx.publish(EVENT_COMPUTE_BACKEND_CHANGED, payload)
        except Exception:
            pass
        self._refresh_canvas_views(ctx)
        self._announce_backend_status(ctx, active)

    def _refresh_canvas_views(self, ctx: Any) -> None:
        try:
            canvas = ctx.get_service(CORE_CANVAS, required=False)
        except Exception:
            canvas = None
        if canvas is None:
            return
        try:
            view_ids = list(canvas.attached_views() or ())
        except Exception:
            view_ids = []
        for view_id in view_ids:
            try:
                canvas.refresh_view(str(view_id))
            except Exception:
                continue

    def _announce_backend_status(self, ctx: Any, active: str) -> None:
        try:
            shell = ctx.get_service(CORE_SHELL, required=False)
        except Exception:
            shell = None
        if shell is None:
            return
        try:
            shell.show_toast("info", f"计算后端已切换：{active}")
        except Exception:
            pass

    def _ensure_load_command(self) -> None:
        """在当前外壳实例的命令表上注册「加载数据源」（已注册或外壳不可用时静默跳过）。"""
        ctx, data = self._ctx, self._data
        if ctx is None or data is None:
            return
        try:
            shell = ctx.get_service(CORE_SHELL, required=False)
        except Exception:
            return
        if shell is None:
            return

        def _load_source(
            path=None,
            *,
            display_name=None,
            activate=True,
            auto_open=True,
            reader_id=None,
            dataset_key=None,
            dataset_keys=None,
            reader_params=None,
            **_kwargs,
        ):
            # 1.x 加载数据文件即自动建立并激活主页；配方恢复/后台导入显式传 auto_open=False。
            if path is None or not str(path).strip():
                return SourceReceipt(False, "invalid_params", "load_source 需要 path 参数。")
            if dataset_key is not None and dataset_keys is not None:
                return SourceReceipt(False, "invalid_params", "dataset_key 和 dataset_keys 只能提供一项。")
            receipt = data.load_source(
                str(path),
                display_name=display_name,
                activate=bool(activate),
                auto_open=bool(auto_open),
                reader_id=reader_id,
                dataset_keys=[dataset_key] if dataset_key is not None else dataset_keys,
                reader_params=reader_params,
            )
            if receipt.source_id and bool(auto_open):
                controller = self._ui_controller
                if controller is not None:
                    try:
                        controller.complete_pending_auto_open(receipt.source_id)
                    except Exception:
                        pass
            return receipt

        try:
            disposable = shell.register_command(COMMAND_LOAD_SOURCE, "加载数据源", _load_source)
        except Exception:
            return
        try:
            ctx.track(disposable)
        except Exception:
            pass

        def _open_axis_dialog(source_id=None, **_kwargs):
            controller = self._ui_controller
            if controller is None:
                return SourceReceipt(False, "stale_instance", "数据插件界面层尚未激活。")
            return controller.open_axis_dialog(None, source_id=source_id)

        try:
            axis_disp = shell.register_command(
                COMMAND_OPEN_AXIS_DIALOG, "重新分配数据源轴", _open_axis_dialog
            )
            ctx.track(axis_disp)
        except Exception:
            pass

        def _apply_calibration(
            source_id=None,
            kind="momentum",
            x=None,
            y=None,
            e=None,
            units=None,
            metadata=None,
            expected_data_generation=None,
            **_kwargs,
        ):
            return data.apply_calibration(
                source_id,
                kind=str(kind or "momentum"),
                x=x,
                y=y,
                e=e,
                units=units,
                metadata=metadata,
                expected_data_generation=expected_data_generation,
            )

        try:
            calib_disp = shell.register_command(
                COMMAND_APPLY_CALIBRATION, "原位应用坐标定标", _apply_calibration
            )
            ctx.track(calib_disp)
        except Exception:
            pass

        def _unload_source(source_id=None, **_kwargs):
            if source_id is None or not str(source_id).strip():
                return SourceReceipt(False, "invalid_params", "unload_source 需要 source_id 参数。")
            return data.unload_source(str(source_id))

        try:
            unload_disp = shell.register_command(
                COMMAND_UNLOAD_SOURCE, "卸载数据源", _unload_source
            )
            ctx.track(unload_disp)
        except Exception:
            pass

        def _set_drawing_ratio(source_id=None, ratio=None, **_kwargs):
            if source_id is None or not str(source_id).strip():
                return SourceReceipt(False, "invalid_params", "set_drawing_ratio 需要 source_id 参数。")
            receipt = data.set_drawing_ratio(str(source_id), ratio)
            if receipt.ok and self._ui_controller is not None:
                self._ui_controller.drawing_ratio_changed(str(source_id))
            return receipt

        try:
            ratio_disp = shell.register_command(
                COMMAND_SET_DRAWING_RATIO, "恢复绘制比例", _set_drawing_ratio
            )
            ctx.track(ratio_disp)
        except Exception:
            pass

    def deactivate(self) -> None:
        self._teardown_ui()
        compute, data = self._compute, self._data
        self._compute = None
        self._data = None
        self._ctx = None
        if compute is not None:
            try:
                compute.close()
            except Exception:
                pass
        if data is not None:
            try:
                data.close()
            except Exception:
                pass

    def export_state(self) -> Optional[Dict[str, Any]]:
        mode = self._state.get("backend_mode", self._fixed_backend_mode)
        if self._compute is not None:
            try:
                mode = str(self._compute.backend_mode())
            except Exception:
                pass
        self._state = {"schema_version": 1, "backend_mode": str(mode)}
        return dict(self._state)

    def restore_state(self, state: Mapping[str, Any]) -> None:
        if not isinstance(state, Mapping):
            return
        if int(state.get("schema_version", 0) or 0) != 1:
            return
        mode = state.get("backend_mode")
        if isinstance(mode, str) and mode in ("Auto", "CPU", "NVIDIA GPU"):
            self._fixed_backend_mode = mode
            self._state = {"schema_version": 1, "backend_mode": mode}
            if self._compute is not None:
                try:
                    self._compute.set_backend_mode(mode)
                except Exception:
                    pass
