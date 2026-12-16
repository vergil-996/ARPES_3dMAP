# -*- coding: utf-8 -*-
"""Agent 2.0 界面辅助：滚轮锁、宽度辅助、Markdown 流式视图、折叠块与输入框。

等价覆盖旧 `ui/agent_common.py` 的通用控件辅助：
- 未获焦点的下拉框/数字框忽略滚轮，避免表单滚动时误改值；
- 宽度辅助：按像素宽度省略文本、可随宽度换行的 FlowLayout（标签/胶囊行）；
- 流式 Markdown 视图：随文本增长自动调整高度，更新时保留选区；
- 折叠块：单行标题展开/收起推理或工具详情；
- 输入框：Enter 发送、Shift+Enter 换行，支持斜杠候选按键优先处理与中文输入法组合态。
"""
from __future__ import annotations

import html
import re
from typing import Any, Callable, List, Optional

from PyQt5 import QtCore, QtGui, QtWidgets


class WheelLockedComboBox(QtWidgets.QComboBox):
    """未获焦点时忽略滚轮，避免滚动页面时误改下拉选项。"""

    def __init__(self, parent: Optional[QtWidgets.QWidget] = None) -> None:
        super().__init__(parent)
        self.setFocusPolicy(QtCore.Qt.StrongFocus)

    def wheelEvent(self, event: Any) -> None:  # noqa: N802 - Qt API
        if self.hasFocus():
            super().wheelEvent(event)
        else:
            event.ignore()


class WheelLockedSpinBox(QtWidgets.QSpinBox):
    """未获焦点时忽略滚轮，避免滚动页面时误改数值。"""

    def __init__(self, parent: Optional[QtWidgets.QWidget] = None) -> None:
        super().__init__(parent)
        self.setFocusPolicy(QtCore.Qt.StrongFocus)

    def wheelEvent(self, event: Any) -> None:  # noqa: N802 - Qt API
        if self.hasFocus():
            super().wheelEvent(event)
        else:
            event.ignore()


def fit_text_width(text: Any, width: int, font: Optional[QtGui.QFont] = None,
                   mode: QtCore.Qt.TextElideMode = QtCore.Qt.ElideRight) -> str:
    """按像素宽度省略文本；宽度无效时原样返回。"""
    value = "" if text is None else str(text)
    try:
        limit = int(width)
    except (TypeError, ValueError):
        return value
    if limit <= 0:
        return value
    metrics = QtGui.QFontMetrics(font if font is not None else QtGui.QFont())
    return str(metrics.elidedText(value, mode, limit))


def text_pixel_width(text: Any, font: Optional[QtGui.QFont] = None) -> int:
    metrics = QtGui.QFontMetrics(font if font is not None else QtGui.QFont())
    return int(metrics.horizontalAdvance("" if text is None else str(text)))


class FlowLayout(QtWidgets.QLayout):
    """可随可用宽度换行的流式布局（宽度辅助）。"""

    def __init__(self, parent: Optional[QtWidgets.QWidget] = None,
                 margin: int = 0, h_spacing: int = 6, v_spacing: int = 4) -> None:
        super().__init__(parent)
        self._items: List[QtWidgets.QLayoutItem] = []
        self._h_spacing = int(h_spacing)
        self._v_spacing = int(v_spacing)
        self.setContentsMargins(margin, margin, margin, margin)

    def addItem(self, item: QtWidgets.QLayoutItem) -> None:  # noqa: N802 - Qt API
        self._items.append(item)

    def count(self) -> int:
        return len(self._items)

    def itemAt(self, index: int) -> Optional[QtWidgets.QLayoutItem]:  # noqa: N802 - Qt API
        if 0 <= index < len(self._items):
            return self._items[index]
        return None

    def takeAt(self, index: int) -> Optional[QtWidgets.QLayoutItem]:  # noqa: N802 - Qt API
        if 0 <= index < len(self._items):
            return self._items.pop(index)
        return None

    def expandingDirections(self) -> QtCore.Qt.Orientations:  # noqa: N802 - Qt API
        return QtCore.Qt.Orientations(QtCore.Qt.Orientations())

    def hasHeightForWidth(self) -> bool:  # noqa: N802 - Qt API
        return True

    def heightForWidth(self, width: int) -> int:  # noqa: N802 - Qt API
        return self._do_layout(QtCore.QRect(0, 0, int(width), 0), True)

    def setGeometry(self, rect: QtCore.QRect) -> None:  # noqa: N802 - Qt API
        super().setGeometry(rect)
        self._do_layout(rect, False)

    def sizeHint(self) -> QtCore.QSize:  # noqa: N802 - Qt API
        margins = self.contentsMargins()
        width = 0
        height = 0
        for item in self._items:
            hint = item.sizeHint()
            width = max(width, hint.width())
            height = max(height, hint.height())
        return QtCore.QSize(width + margins.left() + margins.right(),
                            height + margins.top() + margins.bottom())

    def minimumSize(self) -> QtCore.QSize:  # noqa: N802 - Qt API
        margins = self.contentsMargins()
        width = 0
        height = 0
        for item in self._items:
            hint = item.minimumSize()
            width = max(width, hint.width())
            height = max(height, hint.height())
        return QtCore.QSize(width + margins.left() + margins.right(),
                            height + margins.top() + margins.bottom())

    def _do_layout(self, rect: QtCore.QRect, test_only: bool) -> int:
        margins = self.contentsMargins()
        effective = rect.adjusted(margins.left(), margins.top(), -margins.right(), -margins.bottom())
        x = effective.x()
        y = effective.y()
        line_height = 0
        right = effective.right()
        for item in self._items:
            hint = item.sizeHint()
            next_x = x + hint.width() + self._h_spacing
            if next_x - self._h_spacing > right and line_height > 0:
                x = effective.x()
                y = y + line_height + self._v_spacing
                next_x = x + hint.width() + self._h_spacing
                line_height = 0
            if not test_only:
                item.setGeometry(QtCore.QRect(QtCore.QPoint(x, y), hint))
            x = next_x
            line_height = max(line_height, hint.height())
        return y + line_height - rect.y() + margins.bottom()


def _markdown_to_html(text: str) -> str:
    """小型 Markdown 降级渲染（代码块、粗体、行内代码、列表、标题）。"""
    lines = str(text or "").split("\n")
    out: List[str] = []
    in_code = False
    code_lines: List[str] = []
    for line in lines:
        stripped = line.strip()
        if stripped.startswith("```"):
            if in_code:
                out.append("<pre><code>" + html.escape("\n".join(code_lines)) + "</code></pre>")
                code_lines = []
            in_code = not in_code
            continue
        if in_code:
            code_lines.append(line)
            continue
        if stripped.startswith("### "):
            out.append("<h3>" + html.escape(stripped[4:]) + "</h3>")
            continue
        if stripped.startswith("## "):
            out.append("<h2>" + html.escape(stripped[3:]) + "</h2>")
            continue
        if stripped.startswith("# "):
            out.append("<h1>" + html.escape(stripped[2:]) + "</h1>")
            continue
        if stripped.startswith(("- ", "* ")):
            out.append("<li>" + _inline_markdown(stripped[2:]) + "</li>")
            continue
        if not stripped:
            out.append("<br/>")
            continue
        out.append("<p>" + _inline_markdown(line) + "</p>")
    if in_code and code_lines:
        out.append("<pre><code>" + html.escape("\n".join(code_lines)) + "</code></pre>")
    return "".join(out)


def _inline_markdown(text: str) -> str:
    escaped = html.escape(text)
    escaped = re.sub(r"`([^`]+)`", r"<code>\1</code>", escaped)
    escaped = re.sub(r"\*\*([^*]+)\*\*", r"<b>\1</b>", escaped)
    escaped = re.sub(r"\*([^*]+)\*", r"<i>\1</i>", escaped)
    return escaped


class MarkdownView(QtWidgets.QTextBrowser):
    """随内容增长自动调整高度的只读 Markdown 视图；流式更新保留选区。"""

    def __init__(self, parent: Optional[QtWidgets.QWidget] = None) -> None:
        super().__init__(parent)
        self._source_text = ""
        self.setFrameShape(QtWidgets.QFrame.NoFrame)
        self.setOpenExternalLinks(True)
        self.setVerticalScrollBarPolicy(QtCore.Qt.ScrollBarAlwaysOff)
        self.setHorizontalScrollBarPolicy(QtCore.Qt.ScrollBarAlwaysOff)
        self.setSizePolicy(QtWidgets.QSizePolicy.Preferred, QtWidgets.QSizePolicy.Fixed)
        self.setStyleSheet(
            "background: transparent; border: none;"
            " selection-background-color: palette(highlight);"
            " selection-color: palette(highlighted-text);"
        )
        self.viewport().setAutoFillBackground(False)

    def source_text(self) -> str:
        return self._source_text

    def set_text(self, text: Any) -> None:
        self._source_text = "" if text is None else str(text)
        self.render()
        self.setProperty("bandscopeMarkdownText", self._source_text)

    def append_text(self, delta: Any) -> None:
        self._source_text += "" if delta is None else str(delta)
        self.render()

    def render(self) -> None:
        cursor = self.textCursor()
        anchor, position, selected = cursor.anchor(), cursor.position(), cursor.hasSelection()
        document = self.document()
        setter = getattr(document, "setMarkdown", None)
        if callable(setter):
            try:
                setter(self._source_text)
            except Exception:
                self.setHtml(_markdown_to_html(self._source_text))
        else:
            self.setHtml(_markdown_to_html(self._source_text))
        self._fit()
        if selected:
            last = max(0, self.document().characterCount() - 1)
            restored = self.textCursor()
            restored.setPosition(min(anchor, last))
            restored.setPosition(min(position, last), QtCore.QTextCursor.KeepAnchor)
            self.setTextCursor(restored)

    def resizeEvent(self, event: Any) -> None:  # noqa: N802 - Qt API
        super().resizeEvent(event)
        self._fit()

    def _fit(self) -> None:
        self.document().setTextWidth(max(1, self.viewport().width()))
        self.setFixedHeight(int(self.document().size().height()) + 2)


class FoldWidget(QtWidgets.QWidget):
    """单行标题展开/收起的折叠块（推理过程、记录详情）。"""

    def __init__(self, title: str, body: QtWidgets.QWidget,
                 parent: Optional[QtWidgets.QWidget] = None, *, opened: bool = False) -> None:
        super().__init__(parent)
        layout = QtWidgets.QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(4)
        self.toggle = QtWidgets.QToolButton(self)
        self.toggle.setText(str(title or ""))
        self.toggle.setCheckable(True)
        self.toggle.setChecked(bool(opened))
        self.toggle.setCursor(QtCore.Qt.PointingHandCursor)
        self.toggle.setToolButtonStyle(QtCore.Qt.ToolButtonTextBesideIcon)
        self.toggle.setArrowType(QtCore.Qt.DownArrow if opened else QtCore.Qt.RightArrow)
        self.body = body
        body.setParent(self)
        body.setVisible(bool(opened))
        self.toggle.toggled.connect(self._fold)
        layout.addWidget(self.toggle)
        layout.addWidget(body)

    def _fold(self, open_: bool) -> None:
        self.toggle.setArrowType(QtCore.Qt.DownArrow if open_ else QtCore.Qt.RightArrow)
        self.body.setVisible(bool(open_))

    def set_open(self, open_: bool) -> None:
        if self.toggle.isChecked() != bool(open_):
            self.toggle.setChecked(bool(open_))
        else:
            self._fold(bool(open_))

    def is_open(self) -> bool:
        return bool(self.toggle.isChecked())


class PromptEdit(QtWidgets.QPlainTextEdit):
    """Enter 发送、Shift+Enter 换行；候选列表打开时按键优先交给 key_handler。"""

    submitted = QtCore.pyqtSignal()
    compositionChanged = QtCore.pyqtSignal(bool)

    def __init__(self, parent: Optional[QtWidgets.QWidget] = None) -> None:
        super().__init__(parent)
        self.key_handler: Optional[Callable[[Any], bool]] = None
        self._composing = False

    def is_composing(self) -> bool:
        return self._composing

    def inputMethodEvent(self, event: Any) -> None:  # noqa: N802 - Qt API
        composing = bool(event.preeditString())
        if composing != self._composing:
            self._composing = composing
            self.compositionChanged.emit(composing)
        super().inputMethodEvent(event)

    def keyPressEvent(self, event: Any) -> None:  # noqa: N802 - Qt API
        if self._composing:
            super().keyPressEvent(event)
            return
        if self.key_handler is not None and self.key_handler(event):
            event.accept()
            return
        if (event.key() in (QtCore.Qt.Key_Return, QtCore.Qt.Key_Enter)
                and not (event.modifiers() & QtCore.Qt.ShiftModifier)):
            self.submitted.emit()
            return
        super().keyPressEvent(event)


class MarkdownLabel(QtWidgets.QLabel):
    """在 QLabel 中呈现轻量 Markdown（保持 QLabel 的可查找/可复制行为）。"""

    def __init__(self, parent: Optional[QtWidgets.QWidget] = None) -> None:
        super().__init__(parent)
        self._markdown_text = ""
        self.setWordWrap(True)
        self.setTextFormat(QtCore.Qt.RichText)
        self.setTextInteractionFlags(QtCore.Qt.TextSelectableByMouse)

    def set_text(self, text: Any) -> None:
        self._markdown_text = "" if text is None else str(text)
        self.setText(_markdown_to_html(self._markdown_text))
        self.setProperty("bandscopeMarkdownText", self._markdown_text)

    def markdown_text(self) -> str:
        return self._markdown_text


__all__ = [
    "WheelLockedComboBox", "WheelLockedSpinBox", "fit_text_width", "text_pixel_width",
    "FlowLayout", "MarkdownView", "MarkdownLabel", "FoldWidget", "PromptEdit", "_markdown_to_html",
]
