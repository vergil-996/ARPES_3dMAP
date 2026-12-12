"""Small widgets and messages shared by the agent chat window and its settings page."""
from __future__ import annotations

from PyQt5.QtCore import QSize, Qt, pyqtSignal
from PyQt5.QtWidgets import (
    QFrame, QHBoxLayout, QLabel, QPlainTextEdit, QPushButton, QSizePolicy, QTextBrowser,
    QToolButton, QVBoxLayout, QWidget,
)

from bandscope.agent.tools import Rejected
from bandscope.ui import theme

_HINTS = {
    "view_limit": "已打开六个视图。关闭一格后即可继续，原页面仍保留。",
    "view_not_open": "此页面当前没有打开的视图。",
    "inactive_source": "请先切换到目标数据源。",
    "invalid_value": "控件参数超出范围或格式不正确。",
    "unknown_control": "控件已失效，请重新查询当前页面。",
    "render_pending": "请等待当前页面计算完成。",
    "protected_page": "不能通过 Agent 删除来源主页或受保护的页面。",
    "stale_target": "来源或选区已经改变。请核对页面后重新发起分析。",
    "declined": "你已拒绝本次操作。",
    "not_authorized": "请核对可见来源及导出目录。",
    "no_selections": "请先在来源页框选区域。",
    "file_exists": "该文件已存在，请选择新文件名。",
    "step_limit": "已达到单轮请求上限。",
    "repeated_operation": "模型重复请求相同操作，已阻止重复执行。",
    "budget_exceeded": "已达到时间或用量上限。",
    "invalid_limits": "上限设置不合法，请检查单轮请求上限、上下文长度和单会话用量。",
    "context_exceeded": "对话已超出设置的上下文长度。请调大上下文长度，或新开对话。",
    "no_provider": "还没有配置模型服务。请在「Agent → 模型服务」里添加提供商和密钥。",
    "missing_key": "请填写 API 密钥。",
    "invalid_key": "请检查密钥，不能包含换行或非 ASCII 字符。",
    "invalid_provider": "请填写 1–40 个字符的名称，并检查地址、模型和密钥。",
    "profile_too_large": "配置过长，无法保存到 Windows 凭据管理器。",
    "profile_unavailable": "无法读取已保存的凭据，请检查 Windows 凭据管理器或手动填写密钥。",
    "profile_changed": "已保存的配置发生变化，请重新打开 Agent。",
    "invalid_service": "请填写 HTTPS 或本机服务地址及模型名。",
    "请勿在提问中发送密钥": "请勿在提问中发送密钥。",
    "incomplete_response": "回复被截断或被内容过滤，请缩短任务后重试。",
    "empty_reply": "模型没有返回内容。",
    "unknown_tool": "模型请求了未知的工具。",
    "unexpected_tools": "模型返回了意外的工具调用。",
    "invalid_arguments": "模型给出的工具参数不合法。",
    "busy": "上一项操作尚未完成。",
    "request_conflict": "同一操作编号被用于不同参数。",
    "session_limit": "本次会话的操作记录已满，请新开对话。",
    "unsupported_format": "仅支持导出 CSV 数据和 PDF 图片。",
    "invalid_destination": "文件名不合法，只能在授权目录内新建文件。",
    "revoked": "授权已撤销。",
    "operation_failed": "操作未能完成。",
    "io_error": "读写文件失败。",
    "HTTP 400": "服务拒绝了请求，请检查模型名与参数。",
    "HTTP 401": "服务拒绝了密钥，请重新填写。",
    "HTTP 402": "请检查模型服务账户余额。",
    "HTTP 404": "接口地址或模型名不存在。",
    "HTTP 429": "服务请求过于频繁，请稍后重试。",
    "HTTP 500": "模型服务内部错误，请稍后重试。",
}


def format_tokens(value):
    """1,000,000 reads as 1M and 12,345 as 12.3K."""
    if value >= 1_000_000:
        return f"{value / 1_000_000:.3g}M"
    if value >= 1000:
        return f"{value / 1000:.3g}K"
    return str(value)


def _button(title, callback, kind="secondary"):
    button = QPushButton(title)
    button.setAutoDefault(False)
    button.setCursor(Qt.PointingHandCursor)
    button.clicked.connect(callback)
    theme.style_push_button(button, kind)
    return button


def _icon_button(name, tip, callback, kind="quiet"):
    button = QPushButton()
    button.setProperty("compactIconButton", True)
    button.setAutoDefault(False)
    button.setCursor(Qt.PointingHandCursor)
    button.setToolTip(tip)
    button.setAccessibleName(tip)
    theme.style_push_button(button, kind)
    theme.set_button_icon(button, name, 16, on_accent=kind == "primary")
    button.setIconSize(QSize(16, 16))
    button.clicked.connect(callback)
    return button


def _note(text):
    label = QLabel(text)
    label.setWordWrap(True)
    label.setTextFormat(Qt.PlainText)
    label.setStyleSheet(f"color: {theme.TEXT_2}; font-size: 12px;")
    return label


def _card(title):
    frame = QFrame()
    frame.setObjectName("CardGroup")
    frame.setStyleSheet(theme.card_qss())
    layout = QVBoxLayout(frame)
    layout.setContentsMargins(0, 0, 0, 12)
    layout.setSpacing(8)
    label = QLabel(title)
    label.setStyleSheet(theme.card_title_qss())
    layout.addWidget(label)
    return frame, layout


def _style_form(form):
    from PyQt5.QtWidgets import QFormLayout

    for row in range(form.rowCount()):
        item = form.itemAt(row, QFormLayout.LabelRole)
        if item is not None and item.widget() is not None:
            item.widget().setStyleSheet(theme.field_label_qss())


def _mono(text):
    body = QPlainTextEdit(text)
    body.setReadOnly(True)
    body.setMaximumHeight(180)
    body.setLineWrapMode(QPlainTextEdit.WidgetWidth)
    body.setStyleSheet(f"QPlainTextEdit {{ font-family: {theme.FONT_MONO}; font-size: 11px; }}")
    return body


def _request(turn, replies, on_delta):
    try:
        replies.put((turn.request(on_delta), None))
    except Rejected as exc:
        replies.put((None, exc.code))
    except Exception:
        replies.put((None, "服务不可达、超时或响应无效"))


class _Prompt(QPlainTextEdit):
    """Enter sends, Shift+Enter starts a new line."""

    submitted = pyqtSignal()

    def keyPressEvent(self, event):
        if event.key() in (Qt.Key_Return, Qt.Key_Enter) and not event.modifiers() & Qt.ShiftModifier:
            self.submitted.emit()
            return
        super().keyPressEvent(event)


class _Markdown(QTextBrowser):
    """Rendered text that grows with its content."""

    def __init__(self):
        super().__init__()
        self.text = ""
        self.setFrameShape(QFrame.NoFrame)
        self.setOpenExternalLinks(True)
        self.setVerticalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.setSizePolicy(QSizePolicy.Preferred, QSizePolicy.Fixed)
        self.setStyleSheet("background: transparent; border: none;")
        self.viewport().setAutoFillBackground(False)

    def render(self):
        self.setMarkdown(self.text)
        self._fit()

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self._fit()

    def _fit(self):
        self.document().setTextWidth(max(1, self.viewport().width()))
        self.setFixedHeight(int(self.document().size().height()) + 2)


class _Fold(QWidget):
    """One-line header that reveals its body; the arrow follows the state."""

    def __init__(self, title, body):
        super().__init__()
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(4)
        self.toggle = QToolButton()
        self.toggle.setText(title)
        self.toggle.setCheckable(True)
        self.toggle.setCursor(Qt.PointingHandCursor)
        self.toggle.setToolButtonStyle(Qt.ToolButtonTextBesideIcon)
        self.toggle.setArrowType(Qt.RightArrow)
        self.toggle.setStyleSheet(
            f"QToolButton {{ background: transparent; border: none; color: {theme.TEXT_2};"
            " font-size: 12px; padding: 2px 4px; text-align: left; }}"
            f"QToolButton:hover {{ color: {theme.TEXT_1}; }}")
        self.toggle.toggled.connect(self._fold)
        self.body = body
        body.hide()
        layout.addWidget(self.toggle)
        layout.addWidget(body)

    def _fold(self, open_):
        self.toggle.setArrowType(Qt.DownArrow if open_ else Qt.RightArrow)
        self.body.setVisible(open_)


class _Approval(QFrame):
    """Inline grant request. The turn waits until one of its buttons is pressed."""

    decided = pyqtSignal(bool)

    def __init__(self, title, detail):
        super().__init__()
        self.approved = False
        self.setObjectName("approval")
        self.setStyleSheet(
            f"QFrame#approval {{ background: {theme.BG_2}; border: 1px solid {theme.BORDER_HEX};"
            f" border-radius: {theme.R_M}px; }}")
        layout = QVBoxLayout(self)
        layout.setContentsMargins(12, 10, 12, 10)
        layout.setSpacing(8)
        head = QLabel(title)
        head.setStyleSheet(theme.card_title_qss())
        layout.addWidget(head)
        layout.addWidget(_mono(detail))
        row = QHBoxLayout()
        row.setSpacing(6)
        self.allow = _button("允许", lambda: self._decide(True), "primary")
        self.deny = _button("拒绝", lambda: self._decide(False))
        row.addWidget(self.allow)
        row.addWidget(self.deny)
        row.addStretch(1)
        layout.addLayout(row)
        self.result = _note("")
        self.result.hide()
        layout.addWidget(self.result)

    def _decide(self, approved):
        self.approved = approved
        self._settle("已允许" if approved else "已拒绝")
        self.decided.emit(approved)

    def cancel(self):
        if not self.result.isVisible():
            self._settle("已取消")

    def _settle(self, text):
        self.allow.hide()
        self.deny.hide()
        self.result.setText(text)
        self.result.show()


def _bubble(text):
    label = QLabel(text)
    label.setWordWrap(True)
    label.setTextFormat(Qt.PlainText)
    label.setTextInteractionFlags(Qt.TextSelectableByMouse)
    label.setFixedWidth(min(440, label.fontMetrics().horizontalAdvance(text) + 26))
    label.setStyleSheet(f"background: {theme.BG_4}; color: {theme.TEXT_1};"
                        f" border-radius: {theme.R_L}px; padding: 8px 12px;")
    row = QHBoxLayout()
    row.setContentsMargins(0, 0, 0, 0)
    row.addStretch(1)
    row.addWidget(label)
    holder = QWidget()
    holder.setLayout(row)
    return holder


def _line(text):
    label = _note(text)
    label.setAlignment(Qt.AlignCenter)
    label.setStyleSheet(f"color: {theme.TEXT_3}; font-size: 12px;")
    return label
