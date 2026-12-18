"""Preview and confirmation before one agent session record is written to disk."""
from __future__ import annotations

import time
from pathlib import Path

from PyQt5.QtCore import QStandardPaths, Qt, QUrl
from PyQt5.QtGui import QDesktopServices

from PyQt5.QtWidgets import QDialog, QFileDialog, QMessageBox, QHBoxLayout, QPlainTextEdit, QVBoxLayout

from . import export
from bandscope.ui import theme
from .widgets import _button, _note

PREVIEW_CHARS = 4000
NOTE_CHARS = 2000


def _size(count):
    if count >= 1024 * 1024:
        return f"{count / 1024 / 1024:.1f} MB"
    return f"{max(1, count // 1024)} KB"


def _stamp(value):
    return time.strftime("%Y-%m-%d %H:%M", time.localtime(value)) if value else "-"


class ExportDialog(QDialog):
    """Shows what the bundle holds and what it looks like. Nothing is written here."""

    def __init__(self, session, *, secrets=(), context=None, parent=None):
        super().__init__(parent)
        self.setWindowTitle("导出会话记录")
        self.resize(760, 620)
        self.setObjectName("bandscope_agent_export_dialog")
        self.session = session
        self.config = getattr(parent, "config", None)
        self._secrets = tuple(secrets)
        self._context = dict(context or {})
        self._draft = export.build(session, secrets=self._secrets, context=self._context)
        self._generated_at = self._draft.generated_at
        summary = self._draft.manifest["session"]
        kinds = summary["entries"]
        calls = sum(summary["tool_calls"].values())
        failed = sum(summary["failures"].values())
        layout = QVBoxLayout(self)
        layout.setContentsMargins(16, 14, 16, 14)
        layout.setSpacing(8)
        layout.addWidget(_note(
            f"会话：{summary['title']}\n"
            f"时间：{_stamp(summary['created'])} → {_stamp(summary['updated'])}\n"
            f"条目：{sum(kinds.values())}（用户 {kinds.get('user', 0)} · 回复 {kinds.get('assistant', 0)}"
            f" · 思考 {kinds.get('reasoning', 0)} · 工具 {kinds.get('tool', 0)}"
            f" · 审批 {kinds.get('approval', 0)} · 通知 {kinds.get('notice', 0)}）\n"
            f"工具调用：{calls}（失败 {failed}） · 轮次：{summary['turns']}"
            f" · 计费 tokens：{summary['tokens']}\n"
            f"预计大小：约 {_size(self._draft.size)}"))
        layout.addWidget(_note("以下预览已脱敏。压缩包不会自动上传，请检查后再发送。"))
        text = self._draft.text("session.md")
        if len(text) > PREVIEW_CHARS:
            text = text[:PREVIEW_CHARS] + "\n…[预览已截断，完整内容见压缩包]"
        self.preview = QPlainTextEdit(text)
        self.preview.setObjectName("agent_export_preview")
        self.preview.setReadOnly(True)
        self.preview.setStyleSheet(f"QPlainTextEdit {{ font-family: {theme.FONT_MONO}; font-size: 11px; }}")
        layout.addWidget(self.preview, 1)
        layout.addWidget(_note(f"补充说明（可选，最多 {NOTE_CHARS} 字）：哪里不对、你期望什么"))
        self.note = QPlainTextEdit()
        self.note_edit = self.note
        self.note.setObjectName("agent_export_note")
        self.note.setPlaceholderText("例如：第二次测量后选错了能量层")
        self.note.setMaximumHeight(84)
        layout.addWidget(self.note)
        actions = QHBoxLayout()
        actions.addStretch(1)
        actions.addWidget(_button("取消", self.reject))
        self.save_button = _button("导出…", self._save, "primary")
        self.save_button.setObjectName("agent_export_save")
        actions.addWidget(self.save_button)
        layout.addLayout(actions)

    def bundle(self):
        """The bundle with the note typed here; everything else is what the preview showed."""
        note = self.note.toPlainText().strip()[:NOTE_CHARS]
        return export.build(self.session, note=note, secrets=self._secrets, context=self._context,
                            generated_at=self._generated_at)

    def _save(self):
        folder = ((self.config.export_directory() if self.config else "")
                  or QStandardPaths.writableLocation(QStandardPaths.DocumentsLocation))
        path, _ = QFileDialog.getSaveFileName(
            self, "导出会话记录", str(Path(folder) / export.default_filename(self.session)), "ZIP 压缩包 (*.zip)")
        if not path:
            return
        try:
            export.write_bundle(path, self.bundle())
        except (OSError, ValueError) as exc:
            QMessageBox.warning(self, "BandScope Agent", f"导出失败：{exc}")
            return
        if self.config:
            self.config.set_export_directory(str(Path(path).parent))
        self.accept()
        self._export_done(path)

    def _export_done(self, path):
        box = QMessageBox(self)
        box.setWindowTitle("导出会话记录")
        box.setTextFormat(Qt.PlainText)
        box.setText(f"已导出到\n{path}\n\n压缩包不会自动上传，请检查后再发送。")
        reveal = box.addButton("打开所在文件夹", QMessageBox.ActionRole)
        box.addButton(QMessageBox.Ok)
        box.exec_()
        if box.clickedButton() is reveal:
            QDesktopServices.openUrl(QUrl.fromLocalFile(str(Path(path).parent)))
