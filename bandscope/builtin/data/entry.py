"""Plugin entry for ``builtin.data``: registers ``core.data`` and ``core.compute``."""
from __future__ import annotations

from typing import Any, Dict, Mapping, Optional

from bandscope.builtin.data.compute_service import LocalComputeService
from bandscope.builtin.data.service import DataService
from bandscope.contracts.data import SourceReceipt
from bandscope.contracts.plugin import BandScopePlugin, PluginContext
from bandscope.contracts.services import (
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
    EVENT_WORKSPACE_SOURCE_CHANGED,
    EVENT_WORKSPACE_VIEW_CLOSED,
    EVENT_WORKSPACE_VIEW_OPENED,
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
        data = DataService(
            compute=compute,
            logger=ctx.logger,
            derived_root=derived_root,
            workspace_provider=workspace_provider,
            event_publisher=ctx.publish,
            transforms_provider=lambda: ctx.contributions(EXT_SOURCE_TRANSFORMS),
        )
        compute.set_generation_checker(data.is_generation_current)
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
                plugin_id=PLUGIN_ID,
            )
            token = str(getattr(ctx, "instance_token", "") or "")
            ui_bridge.register_controller(token, controller)
            self._ui_controller = controller
            self._ui_token = token
            for contribution in ui_bridge.build_slot_contributions():
                ctx.contribute(EXT_UI_SLOTS, contribution)
            ctx.subscribe(EVENT_DATA_SOURCE_LOADED, controller._on_sources_event)
            ctx.subscribe(EVENT_DATA_SOURCE_UNLOADED, controller._on_sources_event)
            ctx.subscribe(EVENT_WORKSPACE_SOURCE_CHANGED, controller._on_sources_event)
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

        def _load_source(path=None, *, display_name=None, activate=True, **_kwargs):
            if path is None or not str(path).strip():
                return SourceReceipt(False, "invalid_params", "load_source 需要 path 参数。")
            return data.load_source(
                str(path), display_name=display_name, activate=bool(activate)
            )

        try:
            disposable = shell.register_command(COMMAND_LOAD_SOURCE, "加载数据源", _load_source)
        except Exception:
            return
        try:
            ctx.track(disposable)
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
