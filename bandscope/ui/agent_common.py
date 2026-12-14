"""Small widgets and messages shared by the agent chat window and its settings page."""
from __future__ import annotations

from PyQt5.QtCore import QSize, Qt, QUrl, pyqtSignal
from PyQt5.QtGui import QTextCursor
from PyQt5.QtWidgets import (
    QFrame, QHBoxLayout, QLabel, QPlainTextEdit, QPushButton, QSizePolicy, QTextBrowser,
    QToolButton, QVBoxLayout, QWidget,
)

from bandscope.agent.tools import Rejected
from bandscope.ui import theme

_HINTS = {
    "unpaired_calls": "工具编号缺失或重复，本批没有执行。",
    "recovery_limit": "自动纠错已暂停，请核对目标和参数。",
    "decision_required": "需要确认实际范围或判据后再提交。",
    "not_executed": "前置步骤未完成，已跳过。",
    "write_unknown": "无法确认是否已经写入，请先核对结果页或文件。",
    "result_missing": "先前的结果已变或不存在，请核对原目标。",
    "result_expired": "临时结果已失效，请重新核对页面并试算。",
    "measurement_limit": "测量超过计算或内存上限，请缩小数据范围。",
    "empty_source": "取样范围内没有有效数据。",
    "no_scan": "没有可用的扫描维度。",
    "view_limit": "已打开六个视图。关闭一格后即可继续，原页面仍保留。",
    "view_not_open": "此页面当前没有打开的视图。",
    "inactive_source": "请先切换到目标数据源。",
    "invalid_value": "控件参数超出范围或格式不正确。",
    "unknown_control": "控件已失效，请重新查询当前页面。",
    "render_pending": "请等待当前页面计算完成。",
    "protected_page": "不能通过 Agent 删除来源主页或受保护的页面。",
    "stale_target": "来源或选区已经改变。请核对页面后重新发起分析。",
    "declined": "你已拒绝本次操作。",
    "image_declined": "未发送图片，本轮不再取图。",
    "empty_plot": "所选范围没有可显示的有效样本。",
    "invalid_plot_axis": "图区坐标缺失、重复或非单调，无法可靠定位。请检查坐标轴。",
    "plot_limit": "已达到图片数量或大小上限，请缩小范围或新开一轮。",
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


def measurement_text(receipt):
    """Show the measured quantities separately from any interpretation supplied by a model."""
    meta, axes = receipt["measured"], receipt["axes"]
    lines = []
    if "artifact" in receipt:
        artifact = receipt["artifact"]
        title = "逐帧积分曲线" if artifact == "slice_dos" else artifact[-2:].upper() + " 切片"
        lines.append(f"待确认 · 在原数据源登记一张{title}")
        lines.append("模型给出的判据 · " + " ".join(receipt["criterion"].split()))
    lines.append(f"来源 {receipt['source_id']} · 页面 {receipt['page_id']}")
    limits = []
    for key, (lo, hi) in meta["indices"].items():
        label = axes[key]["label"]
        start, end = meta["coordinates"][key]
        limits.append(f"{label} {start:.6g} 至 {end:.6g}（索引 {lo}–{hi}）")
    lines.append("实测范围 · " + "，".join(limits))
    low, high = meta["frames"]
    lines.append(f"扫描索引 {low}–{high} · 旋转 {meta['rotation']:.5g}° · 含两端")
    if len(meta["boxes"]) > 1:
        a, b = meta["roi_axes"]
        boxes = "，".join(f"{a} {i}–{j} / {b} {k}–{l}" for i, j, k, l in meta["boxes"])
        lines.append("多框并集（索引） · " + boxes)
    if meta["operation"] == "scan":
        checks = "，".join(f"{v['coordinate']:.6g} → {v['total']:.6g}" if v["valid"]
                          else f"{v['coordinate']:.6g} → 无有效点" for v in meta["checks"])
        lines.append(f"{axes['delay']['label']} → 抽查积分 · {checks}")
    else:
        lines.append(f"有效样本 {meta['valid']} · 总和 {meta['total']:.6g} · 均值 {meta['mean']:.6g}")
    if meta.get("candidates"):
        lines.append("青色标记为局部极值候选，物理归属待确认")
    if meta.get("background"):
        background = meta["background"]
        value = f"{background['mean']:.6g}" if background["valid"] else "无有效点"
        lines.append(f"{''.join(meta['roi_axes'])} 外圈背景 · 宽 {background['width']} 格 · 均值 {value}")
    return "\n".join(lines)


def _mono(text):
    body = QPlainTextEdit(text)
    body.setReadOnly(True)
    body.setMaximumHeight(180)
    body.setLineWrapMode(QPlainTextEdit.WidgetWidth)
    # Inside the block: declarations appended after it are ignored.
    body.setStyleSheet(f"QPlainTextEdit {{ font-family: {theme.FONT_MONO}; font-size: 11px;"
                       " selection-background-color: palette(highlight);"
                       " selection-color: palette(highlighted-text); }")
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
        # The application sheet paints selections in BG_4, the colour of the surface behind the reply.
        self.setStyleSheet("background: transparent; border: none;"
                           " selection-background-color: palette(highlight);"
                           " selection-color: palette(highlighted-text);")
        self.viewport().setAutoFillBackground(False)
        # Qt gives a read-only browser an arrow; selectable text should show the I-beam. The browser
        # puts its own arrow back when a link is left, on focus-out and when a link is opened.
        self.viewport().setCursor(Qt.IBeamCursor)
        self.highlighted[QUrl].connect(self._sync_cursor)

    def _sync_cursor(self, link):
        self.viewport().setCursor(Qt.PointingHandCursor if not link.isEmpty() else Qt.IBeamCursor)

    def focusOutEvent(self, event):
        super().focusOutEvent(event)
        self.viewport().setCursor(Qt.IBeamCursor)

    def mouseReleaseEvent(self, event):
        super().mouseReleaseEvent(event)
        self.viewport().setCursor(Qt.PointingHandCursor if self.anchorAt(event.pos()) else Qt.IBeamCursor)

    def render(self):
        cursor = self.textCursor()
        anchor, position, selected = cursor.anchor(), cursor.position(), cursor.hasSelection()
        self.setMarkdown(self.text)
        self._fit()
        if selected:
            # Streaming only appends, so the selected positions still stand for the same text.
            last = max(0, self.document().characterCount() - 1)
            restored = self.textCursor()
            restored.setPosition(min(anchor, last))
            restored.setPosition(min(position, last), QTextCursor.KeepAnchor)
            self.setTextCursor(restored)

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


def _plot_label(pixmap, *, max_height=360):
    image = QLabel()
    image.setAlignment(Qt.AlignCenter)
    image.setPixmap(pixmap.scaled(440, max_height, Qt.KeepAspectRatio, Qt.SmoothTransformation))
    return image


class _Approval(QFrame):
    """Inline grant request. The turn waits until one of its buttons is pressed."""

    decided = pyqtSignal(bool)

    def __init__(self, title, detail, *, preview=None):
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
        if preview is None:
            layout.addWidget(_mono(detail))
        else:
            layout.addWidget(_note(detail))
            layout.addWidget(_plot_label(preview, max_height=300))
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
        self.allow.setEnabled(False)
        self.deny.setEnabled(False)
        self.allow.hide()
        self.deny.hide()
        self.result.setText(text)
        self.result.show()


def _bubble(text):
    label = QLabel(text)
    label.setWordWrap(True)
    label.setTextFormat(Qt.PlainText)
    label.setTextInteractionFlags(Qt.TextSelectableByMouse)
    label.setCursor(Qt.IBeamCursor)
    label.setStyleSheet(f"background: {theme.BG_4}; color: {theme.TEXT_1};"
                        f" border-radius: {theme.R_L}px; padding: 8px 12px;")
    # The layout sizes the label by its own hint, which already includes the real padding.
    label.setMaximumWidth(440)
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
