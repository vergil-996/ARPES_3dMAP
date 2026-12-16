# -*- coding: utf-8 -*-
"""导出会话记录对话框（等价覆盖旧 `ui/agent_export_dialog.py`）。

只展示预览并调用 `builtin.agent.export` 生成脱敏压缩包；不上传、不修改会话状态。
"""
from __future__ import annotations

from typing import Any, Mapping, Optional, Sequence

from PyQt5 import QtWidgets

from . import export as export_module


class ExportDialog(QtWidgets.QDialog):
    def __init__(self, session: Any, *, secrets: Sequence[str] = (),
                 context: Optional[Mapping[str, Any]] = None,
                 parent: Optional[QtWidgets.QWidget] = None) -> None:
        super().__init__(parent)
        self.session = session
        self.secrets = tuple(secrets)
        self.context = dict(context or {})
        self.setWindowTitle("导出会话记录")
        self.setObjectName("bandscope_agent_export_dialog")
        self.resize(640, 480)
        layout = QtWidgets.QVBoxLayout(self)
        layout.addWidget(QtWidgets.QLabel("备注（会写入导出包说明）：", self))
        self.note_edit = QtWidgets.QPlainTextEdit(self)
        self.note_edit.setObjectName("agent_export_note")
        self.note_edit.setMaximumHeight(80)
        layout.addWidget(self.note_edit)
        self.preview = QtWidgets.QPlainTextEdit(self)
        self.preview.setObjectName("agent_export_preview")
        self.preview.setReadOnly(True)
        layout.addWidget(self.preview, 1)
        row = QtWidgets.QHBoxLayout()
        self.save_button = QtWidgets.QPushButton("保存…", self)
        self.save_button.setObjectName("agent_export_save")
        close_button = QtWidgets.QPushButton("关闭", self)
        close_button.clicked.connect(self.reject)
        row.addWidget(self.save_button)
        row.addWidget(close_button)
        layout.addLayout(row)
        self.note_edit.textChanged.connect(self._refresh)
        self.save_button.clicked.connect(self._save)
        self._refresh()

    def bundle(self) -> Any:
        return export_module.build(
            self.session,
            note=self.note_edit.toPlainText(),
            secrets=self.secrets,
            context=self.context,
        )

    def _refresh(self) -> None:
        try:
            bundle = self.bundle()
            names = ", ".join(sorted(bundle.files.keys())) if hasattr(bundle, "files") else ""
            self.preview.setPlainText(f"包含文件：{names}\n大小：{bundle.size} 字节")
        except Exception as exc:  # noqa: BLE001
            self.preview.setPlainText(f"无法生成导出预览：{exc}")

    def _save(self) -> None:
        path, _ = QtWidgets.QFileDialog.getSaveFileName(self, "导出会话记录", "agent-session.zip", "ZIP (*.zip)")
        if path:
            try:
                export_module.write_bundle(path, self.bundle())
            except Exception as exc:  # noqa: BLE001
                QtWidgets.QMessageBox.warning(self, "BandScope Agent", f"导出失败：{exc}")
                return
            self.accept()


__all__ = ["ExportDialog"]
