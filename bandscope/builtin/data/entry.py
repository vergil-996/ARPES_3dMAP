"""Plugin entry for ``builtin.data``: registers ``core.data`` and ``core.compute``."""
from __future__ import annotations

from typing import Any, Dict, Mapping, Optional

from bandscope.builtin.data.compute_service import LocalComputeService
from bandscope.builtin.data.service import DataService
from bandscope.contracts.plugin import BandScopePlugin, PluginContext
from bandscope.contracts.services import (
    CORE_COMPUTE,
    CORE_DATA,
    CORE_WORKSPACE,
    EVENT_WORKSPACE_PAGE_CREATED,
    EVENT_WORKSPACE_PAGE_DELETED,
    EVENT_WORKSPACE_SOURCE_CHANGED,
    EVENT_WORKSPACE_VIEW_CLOSED,
    EVENT_WORKSPACE_VIEW_OPENED,
    EXT_SOURCE_TRANSFORMS,
    SERVICE_CONTRACT_VERSION,
)

PLUGIN_ID = "builtin.data"
PLUGIN_VERSION = "2.0.0"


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

    def deactivate(self) -> None:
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
