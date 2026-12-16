# -*- coding: utf-8 -*-
"""``builtin.denoise`` 的 ``anchor:card.denoise`` 卡片控件。"""
from __future__ import annotations

from typing import Any, Callable, Dict, Mapping, Optional

from PyQt5.QtCore import QObject, pyqtSignal
from PyQt5.QtWidgets import QFrame, QLabel, QVBoxLayout, QWidget

import bandscope.ui.theme as theme
from bandscope.builtin.denoise.pipeline_widget import DenoisePipelineWidget


class _PipelineBridge(QObject):
    state_changed = pyqtSignal(object)


class DenoiseCard(QFrame):
    """去噪卡片：嵌入既有 ``DenoisePipelineWidget`` 并绑定共享源级管线。"""

    def __init__(self, parent: Optional[QWidget] = None, *, pipeline: Any = None) -> None:
        super().__init__(parent)
        self.setObjectName("denoise_card")
        self._pipeline = pipeline
        self._disposed = False
        self._syncing = False
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(6)
        title = QLabel("去噪", self)
        title.setObjectName("denoise_card_title")
        title.setStyleSheet(theme.field_label_qss())
        layout.addWidget(title)
        self.pipeline_widget = DenoisePipelineWidget(self)
        layout.addWidget(self.pipeline_widget)
        self._bridge = _PipelineBridge(self)
        self._bridge.state_changed.connect(self._apply_state)
        self.pipeline_widget.pipeline_edited.connect(self._on_edited)
        self.pipeline_widget.pipeline_committed.connect(self._on_committed)
        self._cleanup_listener: Callable[[], None] = lambda: None
        if pipeline is not None:
            try:
                pipeline.register_widget(self)
            except Exception:
                pass
            try:
                snapshot = pipeline.state_snapshot()
                self._syncing = True
                try:
                    self.pipeline_widget.restore_state(snapshot, block_signals=True)
                finally:
                    self._syncing = False
            except Exception:
                pass
            self._cleanup_listener = self._listen(pipeline)
            try:
                info = pipeline.info()
            except Exception:
                info = None
            if isinstance(info, Mapping):
                self._apply_state(info)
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

    def _on_edited(self) -> None:
        if self._syncing or self._disposed or self._pipeline is None:
            return
        try:
            state = self.pipeline_widget.export_state()
            nodes = state.get("nodes") if isinstance(state, Mapping) else []
            self._pipeline.set_pipeline(nodes or [])
        except Exception:
            return

    def _on_committed(self) -> None:
        if self._syncing or self._disposed or self._pipeline is None:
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
        state = str(payload.get("state") or "")
        if state not in ("idle", "pending", "running", "applied", "error"):
            return
        message = str(payload.get("message") or "")
        try:
            self.pipeline_widget.set_execution_state(state, message)
        except RuntimeError:
            pass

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
