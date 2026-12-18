# -*- coding: utf-8 -*-
"""builtin.spectral_analysis 页内控件：二阶导阈值卡片（写入页面参数并触发重算）。"""
from __future__ import annotations

from typing import Any, Mapping, Optional

from PyQt5.QtCore import Qt
from PyQt5.QtWidgets import QDoubleSpinBox, QFrame, QHBoxLayout, QLabel, QSlider, QVBoxLayout, QWidget

import bandscope.ui.theme as theme
from .common import PAGE_KIND_SECOND_DERIVATIVE, canonical_kind, page_params


class SecondDerivativeThresholdCard(QFrame):
    """二阶导结果页阈值控件：滑块 + 数值框，经 runtime 写回 second_derivative_params。"""

    def __init__(
        self,
        parent: Optional[QWidget] = None,
        *,
        runtime: Any = None,
        workspace: Any = None,
        page_id: Optional[str] = None,
    ) -> None:
        super().__init__(parent)
        self.setObjectName("second_derivative_threshold_card")
        self._runtime = runtime
        self._workspace = workspace
        self._page_id = str(page_id) if page_id else None
        self._syncing = False
        self._disposed = False
        self._slider_scale = 10.0
        layout = QVBoxLayout(self)
        layout.setContentsMargins(8, 6, 8, 6)
        layout.setSpacing(4)
        self.title_label = QLabel("二阶导阈值", self)
        layout.addWidget(self.title_label)
        self.threshold_spin = QDoubleSpinBox(self)
        self.threshold_spin.setDecimals(4)
        self.threshold_spin.setRange(0.0, 1.0e9)
        self.threshold_spin.setSingleStep(0.1)
        self.threshold_spin.setKeyboardTracking(False)
        layout.addWidget(self.threshold_spin)
        row = QHBoxLayout()
        row.setContentsMargins(0, 0, 0, 0)
        row.setSpacing(6)
        self.threshold_slider = QSlider(Qt.Horizontal, self)
        self.threshold_slider.setRange(0, 1000)
        row.addWidget(self.threshold_slider, 1)
        self.value_label = QLabel("0", self)
        self.value_label.setMinimumWidth(48)
        row.addWidget(self.value_label)
        layout.addLayout(row)
        self.threshold_spin.valueChanged.connect(self._on_spin_changed)
        self.threshold_slider.valueChanged.connect(self._on_slider_changed)
        try:
            self.title_label.setStyleSheet(f"color: {theme.TEXT_1};")
            self.value_label.setStyleSheet(f"color: {theme.TEXT_2};")
        except Exception:
            pass
        self.refresh_from_page()

    # ------------------------------------------------------------------ 绑定
    def set_page(self, page_id: Optional[str]) -> None:
        self._page_id = str(page_id) if page_id else None
        self.refresh_from_page()

    def page_id(self) -> Optional[str]:
        return self._page_id

    def _resolved_page(self) -> Any:
        workspace = self._workspace
        if workspace is None:
            return None
        try:
            if self._page_id:
                return workspace.get_page(self._page_id)
            return workspace.active_page()
        except Exception:
            return None

    def _resolve_page_id(self, page: Any) -> Optional[str]:
        if page is not None:
            value = str(getattr(page, "page_id", "") or "")
            if value:
                return value
        return self._page_id

    def current_threshold(self) -> float:
        return float(self.threshold_spin.value())

    def refresh_from_page(self, page: Any = None) -> None:
        if page is None:
            page = self._resolved_page()
        if page is None:
            self.setEnabled(False)
            return
        if canonical_kind(getattr(page, "page_kind", "")) != PAGE_KIND_SECOND_DERIVATIVE:
            self.setEnabled(False)
            return
        self.setEnabled(True)
        self._page_id = self._resolve_page_id(page)
        params = page_params(page)
        raw = None
        nested = params.get("second_derivative_params")
        if isinstance(nested, Mapping) and nested.get("threshold") is not None:
            raw = nested.get("threshold")
        elif params.get("threshold") is not None:
            raw = params.get("threshold")
        try:
            value = float(raw or 0.0)
        except (TypeError, ValueError):
            value = 0.0
        self._apply_value(value)

    def on_workspace_event(self, payload: Any = None) -> None:
        if self._disposed:
            return

        def _call() -> None:
            if self._disposed:
                return
            event_page_id = None
            if isinstance(payload, Mapping):
                event_page_id = payload.get("page_id") or payload.get("target_page_id")
            if self._page_id and event_page_id and str(event_page_id) != self._page_id:
                return
            self.refresh_from_page()

        try:
            from PyQt5.QtCore import QTimer

            QTimer.singleShot(0, _call)
        except Exception:
            _call()

    def dispose(self) -> None:
        self._disposed = True
        self._runtime = None
        self._workspace = None

    # ------------------------------------------------------------------ 数值同步
    def _apply_value(self, value: float) -> None:
        value = max(0.0, float(value))
        self._syncing = True
        try:
            self._slider_scale = max(10.0, value * 2.0 if value > 0 else 10.0)
            self.threshold_spin.blockSignals(True)
            self.threshold_spin.setValue(value)
            self.threshold_spin.blockSignals(False)
            slider_value = int(round(1000.0 * min(value / self._slider_scale, 1.0)))
            self.threshold_slider.blockSignals(True)
            self.threshold_slider.setValue(max(0, min(1000, slider_value)))
            self.threshold_slider.blockSignals(False)
            self.value_label.setText(f"{value:g}")
        finally:
            self._syncing = False

    def _on_slider_changed(self, slider_value: int) -> None:
        if self._syncing:
            return
        value = float(slider_value) / 1000.0 * float(self._slider_scale)
        self._apply_value(value)
        self._commit(value)

    def _on_spin_changed(self, value: float) -> None:
        if self._syncing:
            return
        self._apply_value(float(value))
        self._commit(float(value))

    def _commit(self, value: float) -> None:
        runtime = self._runtime
        if runtime is None or not self._page_id:
            return
        try:
            runtime.set_second_derivative_threshold(self._page_id, threshold=float(value))
        except Exception:
            pass


__all__ = ["SecondDerivativeThresholdCard"]
