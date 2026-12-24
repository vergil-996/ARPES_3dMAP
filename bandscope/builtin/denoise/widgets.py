# -*- coding: utf-8 -*-
"""``builtin.denoise`` 的 ``anchor:card.denoise`` 卡片控件。"""
from __future__ import annotations

from typing import Any, Callable, Dict, Mapping, Optional

from PyQt5.QtCore import QObject, pyqtSignal
from PyQt5.QtWidgets import QFrame, QVBoxLayout, QWidget

from bandscope.builtin.denoise.pipeline_widget import DenoisePipelineWidget
from bandscope.ui.control_page_base import CardGroup


class _PipelineBridge(QObject):
    state_changed = pyqtSignal(object)


class DenoiseCard(QFrame):
    """去噪卡片：以可折叠 ``CardGroup`` 嵌入 ``DenoisePipelineWidget``，并响应聚焦页面切换与祖先谱系操作。"""

    def __init__(self, parent: Optional[QWidget] = None, *, pipeline: Any = None) -> None:
        super().__init__(parent)
        self.setObjectName("denoise_card")
        self._pipeline = pipeline
        self._disposed = False
        self._syncing = False
        self._inspect_level = 0
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(0)
        self.card_group = CardGroup("去噪", self)
        layout.addWidget(self.card_group)
        catalog = getattr(pipeline, "catalog", None) if pipeline is not None else None
        self.pipeline_widget = DenoisePipelineWidget(self.card_group, catalog=catalog)
        self.card_group.body.addWidget(self.pipeline_widget)
        self._bridge = _PipelineBridge(self)
        self._bridge.state_changed.connect(self._apply_state)
        self.pipeline_widget.pipeline_edited.connect(self._on_edited)
        self.pipeline_widget.pipeline_committed.connect(self._on_committed)
        self.pipeline_widget.ancestor_up_requested.connect(self._on_ancestor_up)
        self.pipeline_widget.ancestor_down_requested.connect(self._on_ancestor_down)
        self.pipeline_widget.ancestor_sync_requested.connect(self._on_ancestor_sync)
        self._cleanup_listener: Callable[[], None] = lambda: None
        if pipeline is not None:
            try:
                pipeline.register_widget(self)
            except Exception:
                pass
            self._sync_from_active_page()
            self._cleanup_listener = self._listen(pipeline)
        self.destroyed.connect(lambda *_args: self._cleanup_listener())

    def _listen(self, pipeline: Any) -> Callable[[], None]:
        state = {"removed": False}

        def on_event(payload: Mapping[str, Any]) -> None:
            if self._disposed or state["removed"]:
                return
            try:
                self._bridge.state_changed.emit(dict(payload))
            except RuntimeError:
                pass

        try:
            pipeline.add_listener(on_event)
        except Exception:
            return lambda: None

        def cleanup() -> None:
            if state["removed"]:
                return
            state["removed"] = True
            try:
                pipeline.remove_listener(on_event)
            except Exception:
                pass

        return cleanup

    def _sync_from_active_page(self) -> None:
        pipeline = self._pipeline
        if self._disposed or pipeline is None:
            return
        self._inspect_level = 0
        try:
            ctx = pipeline.page_context() if hasattr(pipeline, "page_context") else {
                "page_dim": "3d",
                "has_4d": False,
                "supported": True,
            }
        except Exception:
            ctx = {"page_dim": "3d", "has_4d": False, "supported": True}
        try:
            nodes = pipeline.current_nodes() if hasattr(pipeline, "current_nodes") else []
        except Exception:
            nodes = []
        self._syncing = True
        try:
            self.pipeline_widget.set_page_context(
                str(ctx.get("page_dim") or "3d"),
                has_4d=bool(ctx.get("has_4d", False)),
                supported=bool(ctx.get("supported", True)),
            )
            self.pipeline_widget.restore_state({"nodes": nodes}, block_signals=True)
            info = pipeline.info()
            if isinstance(info, Mapping):
                st = str(info.get("state") or "")
                if st in ("idle", "pending", "running", "applied", "error"):
                    self.pipeline_widget.set_execution_state(st, str(info.get("message") or ""))
        except Exception:
            pass
        finally:
            self._syncing = False
        self._refresh_ancestor_controls()

    def _refresh_ancestor_controls(self) -> None:
        pipeline = self._pipeline
        if self._disposed or pipeline is None:
            return
        if not hasattr(pipeline, "ancestor_chain") or not hasattr(pipeline, "ancestor_update_status"):
            return
        try:
            chain = pipeline.ancestor_chain()
        except Exception:
            return
        ancestor_count = max(0, len(chain) - 1)
        if self._inspect_level > ancestor_count:
            self._inspect_level = ancestor_count
        from_level = max(1, self._inspect_level)
        try:
            status = pipeline.ancestor_update_status(from_level=from_level)
        except Exception:
            status = {"has_updates": False}
        has_updates = bool(status.get("has_updates", False))
        inspected_title = ""
        inspected_nodes = None
        if self._inspect_level > 0 and self._inspect_level < len(chain):
            entry = chain[self._inspect_level]
            inspected_title = str(entry.get("title") or "")
            inspected_nodes = list(entry.get("nodes") or ())
        self._syncing = True
        try:
            self.pipeline_widget.set_ancestor_controls(
                ancestor_count=ancestor_count,
                inspect_level=self._inspect_level,
                has_updates=has_updates,
                inspected_title=inspected_title,
                inspected_nodes=inspected_nodes,
            )
        except RuntimeError:
            pass
        finally:
            self._syncing = False

    def _on_ancestor_up(self) -> None:
        pipeline = self._pipeline
        if self._disposed or pipeline is None or not hasattr(pipeline, "ancestor_chain"):
            return
        try:
            chain = pipeline.ancestor_chain()
        except Exception:
            return
        max_level = max(0, len(chain) - 1)
        if self._inspect_level < max_level:
            self._inspect_level += 1
            self._refresh_ancestor_controls()

    def _on_ancestor_down(self) -> None:
        if self._disposed or self._pipeline is None:
            return
        if self._inspect_level > 0:
            self._inspect_level -= 1
            self._refresh_ancestor_controls()

    def _on_ancestor_sync(self) -> None:
        pipeline = self._pipeline
        if self._disposed or pipeline is None or not hasattr(pipeline, "sync_ancestors"):
            return
        from_level = max(1, self._inspect_level)
        try:
            pipeline.sync_ancestors(from_level=from_level)
        except Exception as exc:
            self._apply_state({"state": "error", "message": str(exc)})
            return
        self._refresh_ancestor_controls()

    def _on_edited(self) -> None:
        if self._syncing or self._disposed or self._pipeline is None or self._inspect_level > 0:
            return
        try:
            state = self.pipeline_widget.export_state()
            nodes = state.get("nodes") if isinstance(state, Mapping) else []
            self._pipeline.set_pipeline(nodes or [])
        except Exception:
            return

    def _on_committed(self) -> None:
        if self._syncing or self._disposed or self._pipeline is None or self._inspect_level > 0:
            return
        try:
            receipt = self._pipeline.apply_async()
        except Exception as exc:
            self._apply_state({"state": "error", "message": str(exc)})
            return
        if isinstance(receipt, Mapping) and not receipt.get("ok"):
            self._apply_state(
                {
                    "state": str(receipt.get("status") or "error"),
                    "message": str(receipt.get("message") or ""),
                }
            )
            return
        try:
            info = self._pipeline.info()
        except Exception:
            info = None
        if isinstance(info, Mapping):
            self._apply_state(info)

    def _apply_state(self, payload: Mapping[str, Any]) -> None:
        if self._disposed or not isinstance(payload, Mapping):
            return
        event = str(payload.get("event") or "")
        if event == "catalog_changed":
            try:
                self.pipeline_widget.handle_catalog_changed(payload.get("catalog_event"))
            except RuntimeError:
                pass
            return
        if event == "focus_changed":
            self._sync_from_active_page()
            return
        # 若事件来自其他页（如父页刚完成去噪），不覆盖本页状态栏，只刷新本页更新按钮高亮态
        active_pid = None
        if self._pipeline is not None and hasattr(self._pipeline, "active_page_id"):
            try:
                active_pid = self._pipeline.active_page_id()
            except Exception:
                active_pid = None
        event_pid = payload.get("page_id")
        if event_pid is not None and active_pid is not None and str(event_pid) != str(active_pid):
            self._refresh_ancestor_controls()
            return
        if event == "ancestors_synced":
            self._refresh_ancestor_controls()
            return
        state = str(payload.get("state") or "")
        if state in ("idle", "pending", "running", "applied", "error"):
            message = str(payload.get("message") or "")
            try:
                self.pipeline_widget.set_execution_state(state, message)
            except RuntimeError:
                pass
        self._refresh_ancestor_controls()

    def dispose(self) -> None:
        if self._disposed:
            return
        self._disposed = True
        cleanup = self._cleanup_listener
        self._cleanup_listener = lambda: None
        try:
            cleanup()
        except Exception:
            pass
        widget = self.pipeline_widget
        try:
            widget.close()
        except Exception:
            pass
        self._pipeline = None


__all__ = ["DenoiseCard"]
