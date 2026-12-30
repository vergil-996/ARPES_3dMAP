# -*- coding: utf-8 -*-
"""Agent 2.0 界面辅助：滚轮锁、宽度辅助、Markdown 流式视图、折叠块与输入框。

等价覆盖旧 `ui/agent_common.py` 的通用控件辅助：
- 下拉框和数字框忽略滚轮，避免表单滚动时误改值；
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

from bandscope.ui import theme
from bandscope.ui.ui_controls import ChevronComboBox


class WheelLockedComboBox(ChevronComboBox):
    """即使已获焦点，也不允许滚轮改变模型或授权选项。"""

    def __init__(self, parent: Optional[QtWidgets.QWidget] = None) -> None:
        super().__init__(parent)
        self.setFocusPolicy(QtCore.Qt.StrongFocus)

    def wheelEvent(self, event: Any) -> None:  # noqa: N802 - Qt API
        event.ignore()

    def set_model_suggestions(self, names: List[str]) -> None:
        """Filter model IDs without changing the combo's rows or their provider identities."""
        editor = self.lineEdit()
        if not names:
            editor.setCompleter(None)
            return
        completer = editor.completer()
        if completer is None or not isinstance(completer.model(), QtCore.QStringListModel):
            completer = QtWidgets.QCompleter(names, editor)
            completer.setCaseSensitivity(QtCore.Qt.CaseInsensitive)
            completer.setFilterMode(QtCore.Qt.MatchContains)
            completer.setMaxVisibleItems(14)
            editor.setCompleter(completer)
        else:
            completer.model().setStringList(names)


class WheelLockedSpinBox(QtWidgets.QSpinBox):
    """滚动页面时始终忽略滚轮，避免误改数值。"""

    def __init__(self, parent: Optional[QtWidgets.QWidget] = None) -> None:
        super().__init__(parent)
        self.setFocusPolicy(QtCore.Qt.StrongFocus)

    def wheelEvent(self, event: Any) -> None:  # noqa: N802 - Qt API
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


def _button(title, callback, kind="secondary"):
    button = QtWidgets.QPushButton(title)
    button.setAutoDefault(False)
    button.setDefault(False)
    button.setCursor(QtCore.Qt.PointingHandCursor)
    button.clicked.connect(callback)
    theme.style_push_button(button, kind)
    return button


def _icon_button(name, tip, callback, kind="quiet"):
    button = QtWidgets.QPushButton()
    button.setProperty("compactIconButton", True)
    button.setAutoDefault(False)
    button.setDefault(False)
    button.setCursor(QtCore.Qt.PointingHandCursor)
    button.setToolTip(tip)
    button.setAccessibleName(tip)
    theme.style_push_button(button, kind)
    theme.set_button_icon(button, name, 16, on_accent=kind == "primary")
    button.setIconSize(QtCore.QSize(16, 16))
    button.clicked.connect(callback)
    return button


def _note(text):
    label = QtWidgets.QLabel(text)
    label.setWordWrap(True)
    label.setTextFormat(QtCore.Qt.PlainText)
    label.setStyleSheet(f"color: {theme.TEXT_2}; font-size: 12px;")
    return label


def _mono(text):
    body = QtWidgets.QPlainTextEdit(text)
    body.setReadOnly(True)
    body.setMaximumHeight(180)
    body.setLineWrapMode(QtWidgets.QPlainTextEdit.WidgetWidth)
    # Inside the block: declarations appended after it are ignored.
    body.setStyleSheet(f"QPlainTextEdit {{ font-family: {theme.FONT_MONO}; font-size: 11px;"
                       " selection-background-color: palette(highlight);"
                       " selection-color: palette(highlighted-text); }")
    return body


def _bubble(text):
    label = QtWidgets.QLabel(text)
    label.setProperty("i18nSkip", True)
    label.setObjectName("agent_message_user")
    label.setWordWrap(True)
    label.setTextFormat(QtCore.Qt.PlainText)
    label.setTextInteractionFlags(QtCore.Qt.TextSelectableByMouse)
    label.setCursor(QtCore.Qt.IBeamCursor)
    label.setStyleSheet(f"background: {theme.BG_4}; color: {theme.TEXT_1};"
                        f" border-radius: {theme.R_L}px; padding: 8px 12px;")
    # The layout sizes the label by its own hint, which already includes the real padding.
    label.setMaximumWidth(440)
    row = QtWidgets.QHBoxLayout()
    row.setContentsMargins(0, 0, 0, 0)
    row.addStretch(1)
    row.addWidget(label)
    holder = QtWidgets.QWidget()
    holder.setLayout(row)
    return holder


def _line(text):
    label = _note(text)
    label.setAlignment(QtCore.Qt.AlignCenter)
    label.setStyleSheet(f"color: {theme.TEXT_3}; font-size: 12px;")
    return label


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

        self.viewport().setCursor(QtCore.Qt.IBeamCursor)
        self.highlighted[QtCore.QUrl].connect(self._sync_cursor)
        self.apply_theme()

    def apply_theme(self) -> None:
        self.document().setDefaultStyleSheet(
            f"a {{ color: {theme.TEXT_1}; }}"
            f"code, pre {{ background-color: {theme.BG_2}; color: {theme.TEXT_1}; }}"
        )
        if self._source_text:
            self.render()

    def _sync_cursor(self, link):
        self.viewport().setCursor(QtCore.Qt.PointingHandCursor if not link.isEmpty() else QtCore.Qt.IBeamCursor)

    def focusOutEvent(self, event):
        super().focusOutEvent(event)
        self.viewport().setCursor(QtCore.Qt.IBeamCursor)

    def mouseReleaseEvent(self, event):
        super().mouseReleaseEvent(event)
        self.viewport().setCursor(QtCore.Qt.PointingHandCursor if self.anchorAt(event.pos()) else QtCore.Qt.IBeamCursor)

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
            restored.setPosition(min(position, last), QtGui.QTextCursor.KeepAnchor)
            self.setTextCursor(restored)

    def resizeEvent(self, event: Any) -> None:  # noqa: N802 - Qt API
        super().resizeEvent(event)
        self._fit()

    def _fit(self) -> None:
        self.document().setTextWidth(max(1, self.viewport().width()))
        self.setFixedHeight(int(self.document().size().height()) + 2)


class FoldWidget(QtWidgets.QWidget):
    """单行标题展开/收起的折叠块（推理过程、记录详情）。"""

    def __init__(self, title: str, body: QtWidgets.QWidget | Callable[[], QtWidgets.QWidget],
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
        self.toggle.setStyleSheet(
            f"QToolButton {{ background: transparent; border: none; color: {theme.TEXT_2};"
            " font-size: 12px; padding: 2px 4px; text-align: left; }"
            f"QToolButton:hover {{ color: {theme.TEXT_1}; }}")
        layout.addWidget(self.toggle)
        self._factory = body if callable(body) else None
        self.body = None if self._factory else body
        if self.body is not None:
            layout.addWidget(self.body)
        self.toggle.toggled.connect(self._fold)
        self._fold(opened)

    def apply_theme(self) -> None:
        self.toggle.setStyleSheet(
            f"QToolButton {{ background: transparent; border: none; color: {theme.TEXT_2};"
            " font-size: 12px; padding: 2px 4px; text-align: left; }"
            f"QToolButton:hover {{ color: {theme.TEXT_1}; }}")

    def _fold(self, open_: bool) -> None:
        self.toggle.setArrowType(QtCore.Qt.DownArrow if open_ else QtCore.Qt.RightArrow)
        if open_ and self._factory is not None:
            self.body = self._factory()
            self._factory = None
            self.layout().addWidget(self.body)
        if self.body is not None:
            self.body.setVisible(bool(open_))

    def set_open(self, open_: bool) -> None:
        if self.toggle.isChecked() != bool(open_):
            self.toggle.setChecked(bool(open_))
        else:
            self._fold(bool(open_))

    def is_open(self) -> bool:
        return bool(self.toggle.isChecked())


class ReasoningView(QtWidgets.QWidget):
    """Keep only the growing tail in the Markdown document that is laid out per delta."""

    _CHUNK = 8192

    def __init__(self, parent, name):
        super().__init__(parent)
        self._source = ""
        self._offset = 0
        layout = QtWidgets.QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        self.tail = MarkdownView(self)
        self.tail.setObjectName(name)
        layout.addWidget(self.tail)

    def source_text(self):
        return self._source

    @staticmethod
    def _section(text):
        view = MarkdownView()
        view.set_text(text)
        return view

    def set_text(self, text):
        layout = self.layout()
        if not text.startswith(self._source):
            while layout.count() > 1:
                layout.takeAt(0).widget().deleteLater()
            self._offset = 0
        self._source = text
        while len(text) - self._offset > self._CHUNK:
            limit = self._offset + self._CHUNK
            start = self._offset + self._CHUNK // 2
            end = text.rfind("\n\n", start, limit) + 1 or text.rfind("\n", start, limit) + 1 or limit
            part = text[self._offset:end]
            self._offset = end
            fold = FoldWidget(f"较早的思考 · 第 {layout.count()} 段",
                              lambda chunk=part: self._section(chunk), self)
            layout.insertWidget(layout.count() - 1, fold)
        self.tail.set_text(text[self._offset:])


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
        self.setProperty("i18nSkip", True)
        self.setWordWrap(True)
        self.setTextFormat(QtCore.Qt.RichText)
        self.setTextInteractionFlags(QtCore.Qt.TextSelectableByMouse)

    def set_text(self, text: Any) -> None:
        self._markdown_text = "" if text is None else str(text)
        self.setText(_markdown_to_html(self._markdown_text))
        self.setProperty("bandscopeMarkdownText", self._markdown_text)

    def markdown_text(self) -> str:
        return self._markdown_text


def format_tokens(value: Any) -> str:
    """Compact token count for tooltips: 930, 12.4k, 1.20M."""
    try:
        count = int(value or 0)
    except (TypeError, ValueError):
        count = 0
    if count < 1000:
        return str(count)
    if count < 1000000:
        return ("%.1f" % (count / 1000.0)).rstrip("0").rstrip(".") + "k"
    return ("%.2f" % (count / 1000000.0)).rstrip("0").rstrip(".") + "M"


class ContextRing(QtWidgets.QWidget):
    """上下文占用环：弧长是占用比例，中间是百分比。"""

    def __init__(self, parent: Optional[QtWidgets.QWidget] = None) -> None:
        super().__init__(parent)
        self.setObjectName("agent_context_ring")
        self.setFixedSize(28, 28)
        self.setAccessibleName("上下文占用")
        self.share = 0.0
        self.label = "0%"

    def set_usage(self, used: Any, window: Any) -> None:
        try:
            used_value = float(used or 0)
            window_value = float(window or 0)
        except (TypeError, ValueError):
            used_value, window_value = 0.0, 0.0
        share = min(1.0, max(0.0, used_value / window_value)) if window_value > 0 else 0.0
        percent = int(share * 100)
        label = ("%d%%" % percent) if percent or not used_value else "<1%"
        if (share, label) != (self.share, self.label):
            self.share, self.label = share, label
            self.update()

    def paintEvent(self, _event: Any) -> None:  # noqa: N802 - Qt API
        painter = QtGui.QPainter(self)
        painter.setRenderHint(QtGui.QPainter.Antialiasing)
        inset = 3
        box = QtCore.QRectF(inset, inset, self.width() - 2 * inset, self.height() - 2 * inset)
        painter.setPen(QtGui.QPen(QtGui.QColor(theme.BORDER_HEX), 2))
        painter.drawEllipse(box)
        if self.share > 0:
            color = QtGui.QColor(theme.WARNING if self.share >= 0.8 else theme.ACCENT)
            painter.setPen(QtGui.QPen(color, 2))
            painter.drawArc(box, 90 * 16, -round(360 * 16 * self.share))
        font = painter.font()
        for size in (9, 8, 7):
            font.setPixelSize(size)
            if QtGui.QFontMetrics(font).horizontalAdvance(self.label) <= self.width() - 8:
                break
        painter.setFont(font)
        painter.setPen(QtGui.QColor(theme.TEXT_2))
        painter.drawText(self.rect(), QtCore.Qt.AlignCenter, self.label)


_CHIP_TEXT_LIMIT = 150


class ChipWidget(QtWidgets.QFrame):
    """Composer 内的一个已选 Skill/内置模式芯片（长名省略 + tooltip + 关闭按钮）。"""

    def __init__(self, key: Any, full_text: str, on_close: Callable[[], Any], *,
                 closable: bool = True, close_tip: str = "",
                 parent: Optional[QtWidgets.QWidget] = None) -> None:
        super().__init__(parent)
        self.key = key
        self.full_name = str(full_text or "")
        self._on_close = on_close
        self.setObjectName("agentChip")
        self.setStyleSheet(
            f"QFrame#agentChip {{ background: {theme.BG_3}; border: 1px solid {theme.BORDER_HEX};"
            f" border-radius: {theme.R_L}px; }}")
        layout = QtWidgets.QHBoxLayout(self)
        layout.setContentsMargins(8, 2, 4, 2)
        layout.setSpacing(4)
        self.label_widget = QtWidgets.QLabel(self)
        if isinstance(key, tuple) and key[0] == "skill":
            self.label_widget.setProperty("i18nSkip", True)
        self.label_widget.setTextFormat(QtCore.Qt.PlainText)
        self.label_widget.setToolTip(self.full_name)
        self.label_widget.setAccessibleName(self.full_name)
        self.label_widget.setStyleSheet(f"color: {theme.TEXT_1}; font-size: 12px;")
        elided = fit_text_width(self.full_name, _CHIP_TEXT_LIMIT, self.label_widget.font())
        self.label_widget.setText(elided)
        layout.addWidget(self.label_widget)
        self.close_button = QtWidgets.QPushButton("×", self)
        self.close_button.setObjectName("chipClose")
        self.close_button.setFixedSize(18, 18)
        self.close_button.setCursor(QtCore.Qt.PointingHandCursor)
        self.close_button.setAutoDefault(False)
        self.close_button.setDefault(False)
        self.close_button.setAccessibleName("关闭 " + self.full_name)
        self.close_button.setToolTip(close_tip or ("移除 " + self.full_name))
        self.close_button.setEnabled(bool(closable))
        self.close_button.setStyleSheet(
            f"QPushButton {{ background: transparent; border: none; color: {theme.TEXT_2};"
            " font-size: 13px; padding: 0; min-width: 18px; }"
            f"QPushButton:hover {{ color: {theme.TEXT_1}; }}"
            f"QPushButton:disabled {{ color: {theme.TEXT_3}; }}")
        self.close_button.clicked.connect(self._clicked)
        layout.addWidget(self.close_button)

    def apply_theme(self) -> None:
        self.setStyleSheet(
            f"QFrame#agentChip {{ background: {theme.BG_3}; border: 1px solid {theme.BORDER_HEX};"
            f" border-radius: {theme.R_L}px; }}")
        self.label_widget.setStyleSheet(f"color: {theme.TEXT_1}; font-size: 12px;")
        self.close_button.setStyleSheet(
            f"QPushButton {{ background: transparent; border: none; color: {theme.TEXT_2};"
            " font-size: 13px; padding: 0; min-width: 18px; }"
            f"QPushButton:hover {{ color: {theme.TEXT_1}; }}"
            f"QPushButton:disabled {{ color: {theme.TEXT_3}; }}")

    def _clicked(self, _checked: bool = False) -> None:
        if self.close_button.isEnabled() and callable(self._on_close):
            self._on_close()

    @property
    def text(self) -> str:
        return self.label_widget.text()


class ChipRow(QtWidgets.QWidget):
    """流式换行的芯片行；无芯片时整行隐藏且不占布局空间。"""

    def __init__(self, parent: Optional[QtWidgets.QWidget] = None) -> None:
        super().__init__(parent)
        self.setObjectName("agent_chips_row")
        self.flow = FlowLayout(self, margin=0, h_spacing=6, v_spacing=4)
        self.setLayout(self.flow)
        self.setSizePolicy(QtWidgets.QSizePolicy.Expanding, QtWidgets.QSizePolicy.Fixed)
        self.hide()

    def clear(self) -> None:
        while self.flow.count():
            item = self.flow.takeAt(0)
            widget = item.widget() if item is not None else None
            if widget is not None:
                widget.hide()
                widget.setParent(None)
                widget.deleteLater()

    def add_chip(self, chip: QtWidgets.QWidget) -> None:
        self.flow.addWidget(chip)
        self._sync_height()

    def resizeEvent(self, event: Any) -> None:  # noqa: N802 - Qt API
        super().resizeEvent(event)
        self._sync_height()

    def _sync_height(self) -> None:
        width = self.width() if self.width() > 0 else 320
        self.setFixedHeight(max(24, self.flow.heightForWidth(width)))


__all__ = [
    "WheelLockedComboBox", "WheelLockedSpinBox", "fit_text_width", "text_pixel_width",
    "FlowLayout", "MarkdownView", "MarkdownLabel", "FoldWidget", "PromptEdit",
    "ContextRing", "ChipWidget", "ChipRow", "format_tokens", "_markdown_to_html",
]
