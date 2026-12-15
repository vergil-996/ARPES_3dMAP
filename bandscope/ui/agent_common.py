"""Small widgets and messages shared by the agent chat window and its settings page."""
from __future__ import annotations

from PyQt5.QtCore import QPoint, QRect, QSize, Qt, QUrl, pyqtSignal
from PyQt5.QtGui import QTextCursor
from PyQt5.QtWidgets import (
    QFrame, QHBoxLayout, QLabel, QLayout, QPlainTextEdit, QPushButton, QSizePolicy, QSpinBox,
    QTextBrowser, QToolButton, QVBoxLayout, QWidget,
)

from bandscope.agent.tools import Rejected
from bandscope.ui import theme
from bandscope.ui.ui_controls import ChevronComboBox


class WheelLockedComboBox(ChevronComboBox):
    """滚轮不改值：事件留给外层页面，控件只响应点击、键盘和程序设置。"""

    def wheelEvent(self, event):
        event.ignore()


class WheelLockedSpinBox(QSpinBox):
    """滚轮不改值：与 WheelLockedComboBox 相同。"""

    def wheelEvent(self, event):
        event.ignore()


_HINTS = {
    "unpaired_calls": "操作编号缺失或重复，本批操作没有执行。",
    "recovery_limit": "自动修正已暂停，请核对目标和设置。",
    "decision_required": "需要确认实际范围或判据后再提交。",
    "not_executed": "前置步骤未完成，已跳过。",
    "step_cancelled": "这一步你已经取消，不会执行。",
    "write_unknown": "无法确认是否已经写入，请先核对结果页或文件。",
    "result_missing": "先前的结果已变或不存在，请核对原目标。",
    "result_expired": "临时结果已失效，请重新核对页面并试算。",
    "measurement_limit": "测量超过计算或内存上限，请缩小数据范围。",
    "empty_source": "取样范围内没有有效数据。",
    "no_scan": "没有可用的扫描维度。",
    "view_limit": "已打开六个视图。关闭一格后即可继续，原页面仍保留。",
    "view_not_open": "此页面当前没有打开的视图。",
    "inactive_source": "请先切换到目标数据源。",
    "invalid_value": "控件设置超出范围或格式不正确。",
    "unknown_control": "控件已失效，请重新查看当前页面。",
    "render_pending": "请等待当前页面计算完成。",
    "protected_page": "不能删除来源主页或受保护的页面。",
    "stale_target": "来源或选区已经改变。请核对页面后重新发起分析。",
    "target_mismatch": "这次任务只能处理已选定的图，要换图请先更换处理对象。",
    "no_target": "还没有确定处理哪张图，请先选择处理对象。",
    "target_invalid": "处理对象已经失效，这次任务已停下。",
    "target_changed": "处理对象的内容已经变化，请确认后继续。",
    "view_confirm_required": "切换主画面需要先征得你的同意。",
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
    "missing_key": "请填写模型服务密钥。",
    "invalid_key": "请检查密钥，不能包含换行或非英文字符。",
    "invalid_provider": "请填写 1–40 个字符的名称，并检查地址、模型和密钥。",
    "profile_too_large": "配置过长，无法保存到 Windows 凭据管理器。",
    "profile_unavailable": "无法读取已保存的凭据，请检查 Windows 凭据管理器或手动填写密钥。",
    "profile_changed": "已保存的配置发生变化，请重新打开 Agent。",
    "invalid_service": "请填写 HTTPS 或本机服务地址及模型名。",
    "请勿在提问中发送密钥": "请勿在提问中发送密钥。",
    "incomplete_response": "回复被截断或被内容过滤，请缩短任务后重试。",
    "empty_reply": "模型没有返回内容。",
    "unknown_tool": "模型请求了当前不支持的操作。",
    "unexpected_tools": "模型返回了意外的操作请求。",
    "invalid_arguments": "模型给出的操作内容不合法。",
    "busy": "上一项操作尚未完成。",
    "request_conflict": "同一操作编号对应了不同的内容。",
    "session_limit": "本次会话的操作记录已满，请新开对话。",
    "unsupported_format": "仅支持导出 CSV 数据和 PDF 图片。",
    "invalid_destination": "文件名不合法，只能在授权目录内新建文件。",
    "revoked": "授权已撤销。",
    "operation_failed": "操作未能完成。",
    "io_error": "读写文件失败。",
    "HTTP 400": "服务拒绝了请求，请检查模型名和设置。",
    "HTTP 401": "服务拒绝了密钥，请重新填写。",
    "HTTP 402": "请检查模型服务账户余额。",
    "HTTP 404": "服务地址或模型名不存在。",
    "HTTP 429": "服务请求过于频繁，请稍后重试。",
    "HTTP 500": "模型服务内部错误，请稍后重试。",
}


# ------------------------------------------------------------------ task state

WAITING_STATES = ("waiting_answer", "waiting_approval", "waiting_plan")

_STATE_ALIASES = {
    "idle": "idle", "空闲": "idle",
    "preparing": "preparing", "准备": "preparing", "准备中": "preparing",
    "running": "running", "executing": "running", "执行": "running", "执行中": "running",
    "waiting_answer": "waiting_answer", "waiting_answer_user": "waiting_answer",
    "waiting_user_answer": "waiting_answer", "等待回答": "waiting_answer", "等待用户回答": "waiting_answer",
    "waiting_approval": "waiting_approval", "waiting_permission": "waiting_approval",
    "waiting_confirm": "waiting_approval", "等待操作许可": "waiting_approval",
    "等待许可": "waiting_approval", "等待确认": "waiting_approval",
    "waiting_plan": "waiting_plan", "waiting_plan_approval": "waiting_plan",
    "等待计划批准": "waiting_plan", "等待计划": "waiting_plan",
    "waiting_background": "waiting_background", "等待后台结果": "waiting_background",
    "等待后台": "waiting_background", "后台": "waiting_background",
    "paused": "paused", "暂停": "paused", "已暂停": "paused",
    "blocked": "blocked", "受阻": "blocked",
    "done": "done", "completed": "done", "complete": "done", "完成": "done", "已完成": "done",
    "stopped": "stopped", "cancelled": "stopped", "canceled": "stopped",
    "停止": "stopped", "已停止": "stopped",
}


def task_state_kind(state):
    """Classify a controller task state (English key or Chinese label) into one bucket."""
    if state is None:
        return "idle"
    key = str(state).strip().lower()
    if key in _STATE_ALIASES:
        return _STATE_ALIASES[key]
    for marker, kind in (("等待回答", "waiting_answer"), ("等待用户", "waiting_answer"),
                         ("等待操作许可", "waiting_approval"), ("等待确认", "waiting_approval"),
                         ("等待许可", "waiting_approval"), ("等待计划", "waiting_plan"),
                         ("等待后台", "waiting_background"), ("后台", "waiting_background"),
                         ("暂停", "paused"), ("受阻", "blocked"), ("完成", "done"),
                         ("停止", "stopped"), ("取消", "stopped"), ("准备", "preparing")):
        if marker in str(state):
            return kind
    if "wait" in key and "plan" in key:
        return "waiting_plan"
    if "wait" in key and ("approval" in key or "permission" in key or "confirm" in key):
        return "waiting_approval"
    if "wait" in key and "answer" in key:
        return "waiting_answer"
    if "wait" in key and "background" in key:
        return "waiting_background"
    if "paus" in key:
        return "paused"
    if "stop" in key or "cancel" in key:
        return "stopped"
    if "done" in key or "complete" in key or "finish" in key:
        return "done"
    if "block" in key or "fail" in key or "error" in key:
        return "blocked"
    if "run" in key or "execut" in key or "think" in key:
        return "running"
    return "running"


def snapshot_sources(snapshot):
    """Selected source ids in a snapshot, tolerating set/list/tuple or a bare string."""
    value = (snapshot or {}).get("sources")
    if value is None:
        return []
    if isinstance(value, str):
        return [value]
    if isinstance(value, dict):
        return [str(key) for key, enabled in value.items() if enabled]
    try:
        return [str(item) for item in value]
    except TypeError:
        return []


def snapshot_skill_ids(snapshot):
    value = (snapshot or {}).get("skills")
    if value is None:
        return []
    if isinstance(value, str):
        return [value]
    try:
        return [str(item) for item in value]
    except TypeError:
        return []


def snapshot_pending_cards(snapshot):
    value = (snapshot or {}).get("pending_cards")
    if value is None:
        return []
    if isinstance(value, int) and not isinstance(value, bool):
        return [None] * max(0, value)
    if isinstance(value, str):
        return [value]
    try:
        return list(value)
    except TypeError:
        return []


def card_waits_for_user(card):
    """True when a card payload is still waiting for an explicit user decision."""
    if not isinstance(card, dict):
        return False
    kind = card.get("kind")
    status = str(card.get("status") or "").lower()
    if kind == "question":
        return status in ("", "open")
    if kind == "choice":
        return status in ("", "open")
    if kind == "skill_preview":
        return status in ("", "open")
    if kind == "permission":
        return status in ("", "open")
    if kind == "plan":
        return status in ("", "draft", "pending", "proposed")
    return False


# ------------------------------------------------------------------- flow layout

class _FlowLayout(QLayout):
    """Left-to-right layout whose children wrap to the next line when space runs out."""

    def __init__(self, parent=None, margin=0, h_spacing=6, v_spacing=4):
        super().__init__(parent)
        self._items = []
        self._h_spacing = h_spacing
        self._v_spacing = v_spacing
        if parent is not None:
            self.setContentsMargins(margin, margin, margin, margin)

    def addItem(self, item):
        self._items.append(item)

    def count(self):
        return len(self._items)

    def itemAt(self, index):
        if 0 <= index < len(self._items):
            return self._items[index]
        return None

    def takeAt(self, index):
        if 0 <= index < len(self._items):
            return self._items.pop(index)
        return None

    def expandingDirections(self):
        return Qt.Orientations(Qt.Orientation(0))

    def hasHeightForWidth(self):
        return True

    def heightForWidth(self, width):
        return self._do_layout(QRect(0, 0, width, 0), True)

    def setGeometry(self, rect):
        super().setGeometry(rect)
        self._do_layout(rect, False)

    def sizeHint(self):
        return self.minimumSize()

    def minimumSize(self):
        size = QSize()
        for item in self._items:
            size = size.expandedTo(item.minimumSize())
        margins = self.contentsMargins()
        return size + QSize(margins.left() + margins.right(), margins.top() + margins.bottom())

    def _do_layout(self, rect, test_only):
        margins = self.contentsMargins()
        left = rect.x() + margins.left()
        top = rect.y() + margins.top()
        right = rect.right() - margins.right()
        x, y, line_height = left, top, 0
        for item in self._items:
            size = item.sizeHint()
            next_x = x + size.width() + self._h_spacing
            if next_x - self._h_spacing > right + 1 and line_height > 0:
                x = left
                y += line_height + self._v_spacing
                next_x = x + size.width() + self._h_spacing
                line_height = 0
            if not test_only:
                item.setGeometry(QRect(QPoint(x, y), size))
            x = next_x
            line_height = max(line_height, size.height())
        return y + line_height - rect.y() + margins.bottom()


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
    button.setDefault(False)
    button.setCursor(Qt.PointingHandCursor)
    button.clicked.connect(callback)
    theme.style_push_button(button, kind)
    return button


def _icon_button(name, tip, callback, kind="quiet"):
    button = QPushButton()
    button.setProperty("compactIconButton", True)
    button.setAutoDefault(False)
    button.setDefault(False)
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
    """Enter sends, Shift+Enter starts a new line; an open candidate list handles keys first."""

    submitted = pyqtSignal()
    compositionChanged = pyqtSignal(bool)

    def __init__(self, parent=None):
        super().__init__(parent)
        self.key_handler = None
        self._composing = False

    def is_composing(self):
        return self._composing

    def inputMethodEvent(self, event):
        composing = bool(event.preeditString())
        if composing != self._composing:
            self._composing = composing
            self.compositionChanged.emit(composing)
        super().inputMethodEvent(event)

    def keyPressEvent(self, event):
        if self._composing:
            super().keyPressEvent(event)
            return
        if self.key_handler is not None and self.key_handler(event):
            event.accept()
            return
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
            " font-size: 12px; padding: 2px 4px; text-align: left; }"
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
    """Inline grant request kept for compatibility; the dual-mode window uses cards."""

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


class _MissingSkillStore:
    """Stand-in when the Skill store module is unavailable: no Skills, writes refuse."""

    def list(self):
        return []

    def get(self, skill_id):
        return None

    def damaged(self):
        return []

    def save(self, *args, **kwargs):
        raise RuntimeError("Skill store unavailable")

    def rename(self, *args, **kwargs):
        raise RuntimeError("Skill store unavailable")

    def delete(self, *args, **kwargs):
        return False


def open_skill_store(root=None):
    """Return the user Skill store, or an empty stand-in while the module is absent."""
    try:
        from bandscope.agent.skills import SkillStore
    except Exception:
        return _MissingSkillStore()
    try:
        return SkillStore(root)
    except Exception:
        return _MissingSkillStore()
