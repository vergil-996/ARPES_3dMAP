from copy import deepcopy
import math
import uuid
from collections.abc import Mapping

from PyQt5 import sip
from PyQt5.QtCore import (
    QEvent, QMimeData, QObject, QPoint, QPointF, QRect, QRectF, QSize, Qt, QTimer, QSignalBlocker, pyqtSignal, pyqtSlot,
)
from PyQt5.QtGui import QColor, QDrag, QFontMetrics, QPainter, QPainterPath, QPen
from PyQt5.QtWidgets import (
    QAbstractButton,
    QAbstractSpinBox,
    QApplication,
    QCheckBox,
    QComboBox,
    QDialog,
    QDoubleSpinBox,
    QFrame,
    QGridLayout,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMenu,
    QPushButton,
    QScrollArea,
    QSizePolicy,
    QSpinBox,
    QToolButton,
    QVBoxLayout,
    QWidget,
)

from bandscope.builtin.denoise.catalog import (
    BUILTIN_METHOD_DETAILS,
    BUILTIN_METHOD_ORDER,
    DenoiseMethodCatalog,
    DenoiseMethodEntry,
)
from bandscope.contracts.ui import ParameterEditorContext
from bandscope.processing import denoise_config as config
from bandscope.ui.relief_painting import paint_raised_rect
import bandscope.ui.theme as theme


_MIME_TYPE = "application/x-bandscope-denoise-node"
_DEBOUNCE_MS = 600

_METHOD_ORDER = (
    config.GAUSSIAN_METHOD_NAME,
    config.MEDIAN_METHOD_NAME,
    config.SG_METHOD_NAME,
    config.WAVELET_METHOD_NAME,
    config.NLM_METHOD_NAME,
    config.LOW_RANK_METHOD_NAME,
)

_LEGACY_KEYS = {
    config.GAUSSIAN_METHOD_NAME: "gaussian",
    config.MEDIAN_METHOD_NAME: "median",
    config.SG_METHOD_NAME: "sg",
    config.WAVELET_METHOD_NAME: "wavelet",
    config.NLM_METHOD_NAME: "nlmeans",
    config.LOW_RANK_METHOD_NAME: "low_rank",
}

_METHOD_DETAILS = {
    config.GAUSSIAN_METHOD_NAME: ("G", "Gaussian", "按轴抑制随机噪声"),
    config.MEDIAN_METHOD_NAME: ("M", "Median", "去除脉冲与孤立点"),
    config.SG_METHOD_NAME: ("SG", "Savitzky–Golay", "平滑曲线并保留峰形"),
    config.WAVELET_METHOD_NAME: ("W", "Wavelet", "抑制多尺度噪声"),
    config.NLM_METHOD_NAME: ("NLM", "Non-local means", "利用相似结构保留细节"),
    config.LOW_RANK_METHOD_NAME: ("SVD", "Low-rank SVD", "提取数据的主要结构"),
}


def _canonical_name(name):
    if name is None:
        return None
    canonical = config.canonical_method_name(name)
    return None if canonical == "None" else canonical


def _default_params(name):
    canonical = _canonical_name(name)
    factory = getattr(config, "default_method_params", None)
    if callable(factory):
        return deepcopy(factory(canonical))
    defaults = {
        config.GAUSSIAN_METHOD_NAME: config.DEFAULT_GAUSSIAN_PARAMS,
        config.MEDIAN_METHOD_NAME: config.DEFAULT_MEDIAN_PARAMS,
        config.SG_METHOD_NAME: config.DEFAULT_SG_PARAMS,
        config.WAVELET_METHOD_NAME: config.DEFAULT_WAVELET_PARAMS,
        config.NLM_METHOD_NAME: config.DEFAULT_NLMEANS_PARAMS,
        config.LOW_RANK_METHOD_NAME: config.DEFAULT_LOW_RANK_PARAMS,
    }
    return deepcopy(defaults[canonical])


def _default_catalog():
    return DenoiseMethodCatalog()


def _new_node(name, params=None, node_id=None, enabled=True, catalog=None):
    cat = catalog if catalog is not None else _default_catalog()
    entry = cat.get_method(name) if isinstance(name, str) else None
    if entry is not None:
        merged = entry.schema.defaults()
        if isinstance(params, Mapping):
            merged.update(deepcopy(dict(params)))
        node = {
            "id": str(node_id or uuid.uuid4().hex),
            "label": entry.legacy_name if entry.is_builtin else entry.display_name,
            "method_id": entry.method_id,
            "provider_plugin_id": entry.owner_plugin_id,
            "method_version": entry.version,
            "param_version": entry.param_version,
            "params": merged,
            "enabled": bool(enabled),
        }
        return node
    canonical = _canonical_name(name)
    factory = getattr(config, "make_denoise_node", None)
    if callable(factory):
        node = factory(canonical, params=deepcopy(params), node_id=node_id, enabled=enabled)
        return deepcopy(node)
    merged = _default_params(canonical)
    if isinstance(params, Mapping):
        merged.update(deepcopy(dict(params)))
    return {
        "id": str(node_id or uuid.uuid4().hex),
        "label": canonical,
        "params": merged,
        "enabled": bool(enabled),
    }


def _fallback_normalize(nodes, legacy_controls=None):
    legacy_controls = legacy_controls if isinstance(legacy_controls, Mapping) else {}
    normalized = []
    used_ids = set()
    for item in nodes or ():
        if item is None:
            continue
        supplied_id = None
        enabled = True
        params = None
        if isinstance(item, Mapping):
            name = item.get("label") or item.get("method") or item.get("name")
            supplied_id = item.get("id")
            enabled = bool(item.get("enabled", True))
            params = item.get("params")
        else:
            name = item
        if name is None:
            continue
        try:
            canonical = _canonical_name(name)
        except (TypeError, ValueError):
            continue
        if canonical is None:
            continue
        merged = _default_params(canonical)
        legacy = legacy_controls.get(_LEGACY_KEYS[canonical])
        if isinstance(legacy, Mapping):
            merged.update(deepcopy(dict(legacy)))
        if isinstance(params, Mapping):
            merged.update(deepcopy(dict(params)))
        node_id = str(supplied_id or uuid.uuid4().hex)
        if node_id in used_ids:
            node_id = uuid.uuid4().hex
        used_ids.add(node_id)
        normalized.append({
            "id": node_id,
            "label": canonical,
            "params": merged,
            "enabled": enabled,
        })
    return normalized


def _normalize_nodes(nodes, legacy_controls=None, catalog=None):
    cat = catalog if catalog is not None else _default_catalog()
    if legacy_controls is None:
        legacy_controls = {}
    if not isinstance(legacy_controls, Mapping):
        raise ValueError("legacy_controls 必须是键值映射。")
    result = []
    used_ids = set()
    for index, item in enumerate(nodes or (), start=1):
        if item is None:
            continue
        supplied_id = None
        enabled = True
        params = None
        method_id = ""
        provider_plugin_id = ""
        method_version = ""
        param_version = "1"
        if isinstance(item, Mapping):
            method_id = str(item.get("method_id") or "").strip()
            name = item.get("label") or item.get("method") or item.get("name") or method_id
            supplied_id = item.get("id", item.get("node_id"))
            enabled = bool(item.get("enabled", True))
            params = item.get("params")
            provider_plugin_id = str(item.get("provider_plugin_id") or "").strip()
            method_version = str(item.get("method_version") or "").strip()
            param_version = str(item.get("param_version") or "1").strip() or "1"
        else:
            if not isinstance(item, str):
                raise ValueError(f"第 {index} 个去噪节点无效：去噪方法名称必须是字符串，收到 {type(item).__name__}。")
            name = item
        if name is None:
            continue
        if not isinstance(name, str):
            raise ValueError(f"第 {index} 个去噪节点无效：去噪方法名称必须是字符串，收到 {type(name).__name__}。")
        name = name.strip()
        if not name or name == "None":
            continue
        entry = cat.get_method(method_id) if method_id else None
        if entry is None:
            entry = cat.get_method(name)
        node_id = str(supplied_id or uuid.uuid4().hex)
        if node_id in used_ids:
            node_id = uuid.uuid4().hex
        used_ids.add(node_id)
        if entry is not None:
            merged = entry.schema.defaults()
            if entry.is_builtin:
                legacy_key = _LEGACY_KEYS.get(entry.legacy_name)
                if legacy_key and isinstance(legacy_controls.get(legacy_key), Mapping):
                    merged.update(deepcopy(dict(legacy_controls[legacy_key])))
            if isinstance(params, Mapping):
                merged.update(deepcopy(dict(params)))
            result.append({
                "id": node_id,
                "label": entry.legacy_name if entry.is_builtin else entry.display_name,
                "method_id": entry.method_id,
                "provider_plugin_id": entry.owner_plugin_id,
                "method_version": entry.version,
                "param_version": entry.param_version,
                "params": merged,
                "enabled": enabled,
            })
        elif method_id or provider_plugin_id or ":" in name:
            # 缺失/未安装的外部算法：保留位置、开关与原始参数
            result.append({
                "id": node_id,
                "label": name,
                "method_id": method_id or name,
                "provider_plugin_id": provider_plugin_id or (name.split(":", 1)[0] if ":" in name else ""),
                "method_version": method_version,
                "param_version": param_version,
                "params": deepcopy(dict(params)) if isinstance(params, Mapping) else {},
                "enabled": enabled,
            })
        else:
            raise ValueError(f"第 {index} 个去噪节点无效：未知去噪方法：{name!r}。")
    return result


def _parameter_specs(name):
    common = {
        config.GAUSSIAN_METHOD_NAME: (
            {"key": "sigma_kx", "label": "Kx 标准差", "kind": "float", "min": 0.0, "max": 20.0, "step": 0.1, "hint": "σ，采样点；0 表示不平滑该轴"},
            {"key": "sigma_ky", "label": "Ky 标准差", "kind": "float", "min": 0.0, "max": 20.0, "step": 0.1, "hint": "σ，采样点；0 表示不平滑该轴"},
            {"key": "sigma_e", "label": "E 标准差", "kind": "float", "min": 0.0, "max": 20.0, "step": 0.1, "hint": "σ，采样点；0 表示不平滑该轴"},
        ),
        config.MEDIAN_METHOD_NAME: (
            {"key": "size_kx", "label": "Kx 窗口", "kind": "int", "min": 1, "max": config.MAX_MEDIAN_SIZE, "step": 2, "odd": True, "hint": "采样点，正奇数；1 表示不平滑该轴"},
            {"key": "size_ky", "label": "Ky 窗口", "kind": "int", "min": 1, "max": config.MAX_MEDIAN_SIZE, "step": 2, "odd": True, "hint": "采样点，正奇数；1 表示不平滑该轴"},
            {"key": "size_e", "label": "E 窗口", "kind": "int", "min": 1, "max": config.MAX_MEDIAN_SIZE, "step": 2, "odd": True, "hint": "采样点，正奇数；1 表示不平滑该轴"},
        ),
        config.SG_METHOD_NAME: (
            {"key": "window_length", "label": "滑动窗口", "kind": "int", "min": 3, "max": 9999, "step": 2, "odd": True, "hint": "采样点，不小于 3 的奇数"},
            {"key": "polyorder", "label": "多项式阶数", "kind": "int", "min": 0, "max": config.MAX_SG_POLYORDER, "step": 1, "hint": "无量纲，必须小于窗口长度"},
            {"key": "smoothing_axis", "label": "滑动轴", "kind": "choice", "options": (("E 轴", "e"), ("Kx 轴", "kx"), ("Ky 轴", "ky")), "hint": "沿所选采样轴执行局部多项式拟合"},
        ),
        config.WAVELET_METHOD_NAME: (
            {"key": "wavelet", "label": "小波基", "kind": "choice", "options": tuple((value, value) for value in config.WAVELET_OPTIONS), "hint": "PyWavelets 离散小波族"},
            {"key": "level", "label": "分解层数", "kind": "int", "min": 1, "max": 6, "step": 1, "hint": "无量纲；有效上限由数据形状决定"},
            {"key": "threshold_rule", "label": "阈值规则", "kind": "choice", "options": tuple((value, value) for value in config.THRESHOLD_RULE_OPTIONS), "hint": "通用阈值、SURE 或 Bayes 估计"},
            {"key": "threshold_mode", "label": "阈值模式", "kind": "choice", "options": tuple((value, value) for value in config.THRESHOLD_MODE_OPTIONS), "hint": "soft 软阈值或 hard 硬阈值"},
            {"key": "strength", "label": "阈值强度", "kind": "float", "min": 0.0, "max": 10.0, "step": 0.1, "hint": "无量纲；0 表示不收缩细节系数"},
            {"key": "noise_sigma", "label": "噪声 σ", "kind": "float", "min": 0.0, "max": 1.0e9, "step": 0.01, "hint": "数据强度单位；0 表示由 MAD 自动估计"},
        ),
        config.NLM_METHOD_NAME: (
            {"key": "patch_size", "label": "相似块边长", "kind": "int", "min": 1, "max": config.MAX_NLM_PATCH_SIZE, "step": 2, "odd": True, "hint": "采样点，正奇数"},
            {"key": "patch_distance", "label": "搜索半径", "kind": "int", "min": 1, "max": config.MAX_NLM_PATCH_DISTANCE, "step": 1, "hint": "采样点，正整数"},
            {"key": "h_scale", "label": "滤波倍率", "kind": "float", "min": 0.01, "max": 100.0, "step": 0.05, "hint": "无量纲；实际 h 为倍率乘以噪声 σ"},
            {"key": "noise_sigma", "label": "噪声 σ", "kind": "float", "min": 0.0, "max": 1.0e9, "step": 0.01, "hint": "数据强度单位；0 表示自动估计"},
        ),
        config.LOW_RANK_METHOD_NAME: (
            {"key": "rank", "label": "保留秩", "kind": "int", "min": 1, "max": 9999, "step": 1, "hint": "无量纲；有效上限由每个时间帧的数据形状决定"},
        ),
    }
    return deepcopy(common[name])


def _number_text(value):
    if isinstance(value, float):
        return f"{value:.6g}"
    return str(value)


def _parameter_summary(node, catalog=None):
    cat = catalog if catalog is not None else _default_catalog()
    mid = str(node.get("method_id") or "").strip()
    entry = cat.get_method(mid) if mid else None
    if entry is None:
        entry = cat.get_method(node.get("label"))
    if entry is not None:
        return entry.summary_text(node.get("params") or {})
    params = node.get("params") or {}
    if params:
        preview = " · ".join(f"{k}={_number_text(v)}" for k, v in list(params.items())[:3])
        return f"算法缺失 · {preview}"
    return "算法缺失 · 原始参数已保留"


class _PrecisionDoubleSpinBox(QDoubleSpinBox):
    def textFromValue(self, value):
        return f"{value:.6f}".rstrip("0").rstrip(".")


class _ElidedLabel(QLabel):
    def __init__(self, text="", parent=None):
        super().__init__(text, parent)
        self._full_text = str(text)
        self.setProperty("i18nSkip", True)
        self.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)

    def set_full_text(self, text):
        self._full_text = str(text)
        self._elide()

    def retranslate_ui(self):
        self._elide()

    def _elide(self):
        from bandscope.ui.i18n import display_text
        translated = display_text(self._full_text, "builtin.denoise")
        self.setToolTip(translated)
        metrics = QFontMetrics(self.font())
        super().setText(metrics.elidedText(translated, Qt.ElideRight, max(0, self.width())))

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self._elide()


class _StatusIndicator(QWidget):
    def __init__(self, parent=None):
        super().__init__(parent)
        self._state = "idle"
        self._angle = 0
        self._timer = QTimer(self)
        self._timer.setInterval(80)
        self._timer.timeout.connect(self._advance)
        self.setFixedSize(16, 16)

    def set_state(self, state):
        self._state = state
        if state == "running" and self.isVisible():
            self._timer.start()
        else:
            self._timer.stop()
        self.update()

    def _advance(self):
        self._angle = (self._angle + 30) % 360
        self.update()

    def showEvent(self, event):
        super().showEvent(event)
        if self._state == "running":
            self._timer.start()

    def hideEvent(self, event):
        self._timer.stop()
        super().hideEvent(event)

    def paintEvent(self, _event):
        painter = QPainter(self)
        painter.setRenderHint(QPainter.Antialiasing)
        rect = QRectF(self.rect()).adjusted(3, 3, -3, -3)
        if self._state == "running":
            painter.setPen(QPen(QColor(theme.ACCENT), 1.8, Qt.SolidLine, Qt.RoundCap))
            painter.drawArc(rect, -self._angle * 16, 285 * 16)
            return
        color = QColor(theme.DANGER if self._state == "error" else theme.TEXT_3 if self._state == "idle" else theme.ACCENT)
        painter.setPen(QPen(color, 1.4))
        painter.setBrush(color if self._state in ("applied", "error") else Qt.NoBrush)
        painter.drawEllipse(rect)
        if self._state == "pending":
            painter.setBrush(color)
            painter.drawEllipse(rect.center(), 1.4, 1.4)


class _StateDot(QWidget):
    clicked = pyqtSignal()

    def __init__(self, parent=None):
        super().__init__(parent)
        self._state = "idle"
        self._enabled_node = True
        self.setFixedSize(20, 20)
        self.setCursor(Qt.PointingHandCursor)
        self.setFocusPolicy(Qt.StrongFocus)
        self.setAccessibleName("启停去噪节点")

    def set_state(self, state, enabled_node):
        self._state = state
        self._enabled_node = bool(enabled_node)
        self.setToolTip("点击停用此节点" if enabled_node else "点击启用此节点")
        self.update()

    def mouseReleaseEvent(self, event):
        if event.button() == Qt.LeftButton and self.rect().contains(event.pos()):
            self.clicked.emit()
            event.accept()
            return
        super().mouseReleaseEvent(event)

    def keyPressEvent(self, event):
        if event.key() in (Qt.Key_Return, Qt.Key_Enter, Qt.Key_Space):
            self.clicked.emit()
            event.accept()
            return
        super().keyPressEvent(event)

    def paintEvent(self, _event):
        painter = QPainter(self)
        painter.setRenderHint(QPainter.Antialiasing)
        rect = QRectF(self.rect()).adjusted(6, 6, -6, -6)
        if not self._enabled_node:
            color = QColor(theme.TEXT_3)
            painter.setBrush(Qt.NoBrush)
        elif self._state == "error":
            color = QColor(theme.DANGER)
            painter.setBrush(color)
        else:
            color = QColor(theme.ACCENT if self._state in ("running", "applied") else theme.TEXT_2)
            painter.setBrush(color if self._state == "applied" else Qt.NoBrush)
        painter.setPen(QPen(color, 1.4))
        painter.drawEllipse(rect)
        if self._enabled_node and self._state == "running":
            painter.setBrush(color)
            painter.drawEllipse(rect.adjusted(2, 2, -2, -2))


class _NodeRail(QWidget):
    def __init__(self, parent=None):
        super().__init__(parent)
        self.first = False
        self.last = False
        self.setFixedWidth(24)
        self.dot = _StateDot(self)
        self.dot.move(2, 21)

    def paintEvent(self, _event):
        painter = QPainter(self)
        painter.setRenderHint(QPainter.Antialiasing)
        x = self.width() / 2.0
        start = 31.0 if self.first else 0.0
        end = 31.0 if self.last else float(self.height())
        if end > start:
            painter.setPen(QPen(QColor(theme.BORDER_HEX), 1.2))
            painter.drawLine(int(round(x)), int(start), int(round(x)), int(end))


class _DragGrip(QWidget):
    def __init__(self, node_id, pipeline, parent=None):
        super().__init__(parent)
        self.node_id = node_id
        self.pipeline = pipeline
        self._press_position = None
        self.setFixedSize(16, 28)
        self.setCursor(Qt.SizeAllCursor)
        self.setToolTip("拖动调整执行顺序")
        self.setAccessibleName("拖动节点排序")

    def mousePressEvent(self, event):
        if event.button() == Qt.LeftButton:
            self._press_position = event.pos()
            event.accept()
            return
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event):
        if self._press_position is None or not event.buttons() & Qt.LeftButton:
            return
        if (event.pos() - self._press_position).manhattanLength() < QApplication.startDragDistance():
            return
        press_position = self._press_position
        self._press_position = None
        mime = QMimeData()
        mime.setData(_MIME_TYPE, self.node_id.encode("utf-8"))
        mime.setText(self.node_id)
        drag = QDrag(self)
        drag.setMimeData(mime)
        card = self.parent()
        drag.setPixmap(card.grab())
        drag.setHotSpot(self.mapTo(card, press_position))
        drag.exec_(Qt.MoveAction)
        self.pipeline._clear_drop_indicator()
        event.accept()

    def mouseReleaseEvent(self, event):
        self._press_position = None
        super().mouseReleaseEvent(event)

    def paintEvent(self, _event):
        painter = QPainter(self)
        painter.setRenderHint(QPainter.Antialiasing)
        painter.setPen(QPen(QColor(theme.TEXT_3), 1.25, Qt.SolidLine, Qt.RoundCap))
        for y in (9, 14, 19):
            painter.drawLine(QPoint(5, y), QPoint(11, y))


class _NodeCard(QFrame):
    activated = pyqtSignal(str)
    more_requested = pyqtSignal(str, object)

    def __init__(self, node, position, pipeline, parent=None):
        super().__init__(parent)
        self.node_id = node["id"]
        self.pipeline = pipeline
        self._press_position = None
        self._drop_edge = None
        self.setObjectName("denoise_node")
        self.setProperty("nodeEnabled", bool(node["enabled"]))
        self.setAcceptDrops(True)
        self.setFocusPolicy(Qt.StrongFocus)
        self.setCursor(Qt.PointingHandCursor)
        self.setAccessibleName(f"去噪节点 {position + 1}：{node['label']}")
        self.setAccessibleDescription("点击打开参数设置")
        self.setToolTip(f"{node['label']}\n点击打开参数设置；拖动左侧手柄调整执行顺序。")
        self.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Preferred)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(10, 11, 10, 11)
        layout.setSpacing(7)
        header = QHBoxLayout()
        header.setSpacing(7)
        self.grip = _DragGrip(self.node_id, pipeline, self)
        header.addWidget(self.grip)
        index = QLabel(f"{position + 1:02d}")
        index.setObjectName("denoise_node_index")
        header.addWidget(index)
        self.title = _ElidedLabel(node["label"])
        self.title.setObjectName("denoise_node_title")
        header.addWidget(self.title, 1)
        self.more = QToolButton()
        self.more.setObjectName("denoise_node_more")
        self.more.setText("⋯")
        self.more.setCursor(Qt.PointingHandCursor)
        self.more.setFixedSize(28, 26)
        self.more.setToolTip("节点操作")
        self.more.setAccessibleName(f"{node['label']} 更多操作")
        self.more.clicked.connect(lambda: self.more_requested.emit(self.node_id, self.more))
        header.addWidget(self.more, 0, Qt.AlignTop)
        layout.addLayout(header)

        self.summary = QLabel(_parameter_summary(node, catalog=getattr(pipeline, "_catalog", None)))
        self.summary.setObjectName("denoise_node_summary")
        self.summary.setWordWrap(True)
        self.summary.setTextInteractionFlags(Qt.NoTextInteraction)
        self.summary.setCursor(Qt.PointingHandCursor)
        self.summary.setAccessibleName("参数摘要，点击打开参数设置")
        layout.addWidget(self.summary)
        entry = pipeline._entry_for_node(node) if hasattr(pipeline, "_entry_for_node") else None
        is_missing = entry is None or not entry.available
        if is_missing:
            reason = entry.unavailable_reason if entry is not None and entry.unavailable_reason else "算法缺失 · 原始参数已保留"
            hint_text = f"不可用：{reason}" if node["enabled"] else "已停用 · 算法缺失"
            show_hint = True
        else:
            hint_text = "" if node["enabled"] else "已停用 · 仍可点击调参"
            show_hint = not node["enabled"]
        self.hint = QLabel(hint_text)
        self.hint.setObjectName("denoise_node_hint")
        self.hint.setVisible(show_hint)
        layout.addWidget(self.hint)

    def set_drop_edge(self, edge):
        if self._drop_edge == edge:
            return
        self._drop_edge = edge
        self.update()

    def mousePressEvent(self, event):
        if event.button() == Qt.LeftButton:
            self._press_position = event.pos()
            event.accept()
            return
        super().mousePressEvent(event)

    def mouseReleaseEvent(self, event):
        if event.button() == Qt.LeftButton and self._press_position is not None:
            moved = (event.pos() - self._press_position).manhattanLength()
            self._press_position = None
            if moved < QApplication.startDragDistance() and self.rect().contains(event.pos()):
                self.activated.emit(self.node_id)
            event.accept()
            return
        super().mouseReleaseEvent(event)

    def keyPressEvent(self, event):
        if event.key() in (Qt.Key_Return, Qt.Key_Enter, Qt.Key_Space):
            self.activated.emit(self.node_id)
            event.accept()
            return
        super().keyPressEvent(event)

    def dragEnterEvent(self, event):
        if event.mimeData().hasFormat(_MIME_TYPE):
            event.acceptProposedAction()
            return
        event.ignore()

    def dragMoveEvent(self, event):
        if not event.mimeData().hasFormat(_MIME_TYPE):
            event.ignore()
            return
        edge = "bottom" if event.pos().y() >= self.height() / 2 else "top"
        self.pipeline._show_drop_indicator(self, edge)
        event.acceptProposedAction()

    def dragLeaveEvent(self, event):
        self.set_drop_edge(None)
        super().dragLeaveEvent(event)

    def dropEvent(self, event):
        if not event.mimeData().hasFormat(_MIME_TYPE):
            event.ignore()
            return
        source = bytes(event.mimeData().data(_MIME_TYPE)).decode("utf-8")
        after = event.pos().y() >= self.height() / 2
        self.pipeline._clear_drop_indicator()
        self.pipeline._drop_node(source, self.node_id, after=after)
        event.acceptProposedAction()

    def paintEvent(self, event):
        super().paintEvent(event)
        if self._drop_edge is None:
            return
        painter = QPainter(self)
        painter.setRenderHint(QPainter.Antialiasing)
        painter.setPen(QPen(QColor(theme.ACCENT), 2.0, Qt.SolidLine, Qt.RoundCap))
        y = 2 if self._drop_edge == "top" else self.height() - 3
        painter.drawLine(QPoint(10, y), QPoint(self.width() - 10, y))


class _NodeRow(QWidget):
    def __init__(self, node, position, count, pipeline, parent=None):
        super().__init__(parent)
        self.setAcceptDrops(False)
        layout = QHBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0 if position == count - 1 else 8)
        layout.setSpacing(3)
        self.rail = _NodeRail(self)
        self.rail.first = position == 0
        self.rail.last = position == count - 1
        self.card = _NodeCard(node, position, pipeline, self)
        layout.addWidget(self.rail)
        layout.addWidget(self.card, 1)
        self.rail.dot.clicked.connect(lambda: pipeline._toggle_node(node["id"]))


class _EmptyGlyph(QWidget):
    def __init__(self, parent=None):
        super().__init__(parent)
        self.setFixedSize(52, 44)

    def paintEvent(self, _event):
        painter = QPainter(self)
        painter.setRenderHint(QPainter.Antialiasing)
        painter.setPen(QPen(QColor(theme.TEXT_3), 1.2))
        painter.setBrush(Qt.NoBrush)
        for offset in (12, 6, 0):
            rect = QRectF(8 + offset / 2, 4 + offset, 36 - offset, 12)
            painter.drawRoundedRect(rect, 4, 4)
        painter.setBrush(QColor(theme.BG_2))
        painter.drawEllipse(QPoint(26, 38), 3, 3)


class _EmptyState(QWidget):
    def __init__(self, parent=None):
        super().__init__(parent)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(12, 22, 12, 20)
        glyph = _EmptyGlyph(self)
        layout.addWidget(glyph, 0, Qt.AlignHCenter)


class _MethodChoice(QFrame):
    activated = pyqtSignal(str)

    def __init__(self, entry, parent=None):
        super().__init__(parent)
        if isinstance(entry, DenoiseMethodEntry):
            self.entry = entry
            self.name = entry.legacy_name if entry.is_builtin else entry.method_id
            display_title = entry.display_name
            badge = entry.badge
            if entry.is_builtin:
                description = entry.description
            else:
                dims_text = "/".join(entry.applicable_dims) if entry.applicable_dims else "3D/4D"
                if entry.available:
                    desc_head = entry.description or "外部去噪算法"
                    description = f"{desc_head} · {entry.owner_plugin_id} ({dims_text})"
                else:
                    description = f"不可用：{entry.unavailable_reason or '扩展未就绪'} · {entry.owner_plugin_id}"
            self._available = bool(entry.available)
        else:
            self.entry = None
            self.name = str(entry)
            display_title = self.name
            badge, _english, description = _METHOD_DETAILS[self.name]
            self._available = True
        self._pressed = False
        self.setObjectName("denoise_method_choice")
        self.setProperty("methodAvailable", self._available)
        self.setEnabled(self._available)
        self.setCursor(Qt.PointingHandCursor if self._available else Qt.ForbiddenCursor)
        self.setFocusPolicy(Qt.StrongFocus if self._available else Qt.NoFocus)
        self.setMinimumHeight(64)
        self.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)
        self.setAccessibleName(f"添加 {display_title}")
        layout = QHBoxLayout(self)
        layout.setContentsMargins(11, 9, 11, 9)
        layout.setSpacing(10)
        badge_label = QLabel(badge)
        badge_label.setObjectName("denoise_method_badge")
        badge_label.setAlignment(Qt.AlignCenter)
        badge_label.setFixedSize(36, 36)
        layout.addWidget(badge_label, 0, Qt.AlignVCenter)
        text_layout = QVBoxLayout()
        text_layout.setSpacing(3)
        title = QLabel(display_title)
        title.setObjectName("denoise_method_title")
        text_layout.addWidget(title)
        subtitle = QLabel(description)
        subtitle.setObjectName("denoise_method_description")
        subtitle.setWordWrap(True)
        text_layout.addWidget(subtitle)
        layout.addLayout(text_layout, 1)

    def mousePressEvent(self, event):
        if event.button() == Qt.LeftButton and self._available:
            self._pressed = True
            event.accept()
            return
        super().mousePressEvent(event)

    def mouseReleaseEvent(self, event):
        if event.button() == Qt.LeftButton and self._pressed and self._available:
            self._pressed = False
            if self.rect().contains(event.pos()):
                self.activated.emit(self.name)
            event.accept()
            return
        super().mouseReleaseEvent(event)

    def keyPressEvent(self, event):
        if self._available and event.key() in (Qt.Key_Return, Qt.Key_Enter, Qt.Key_Space):
            self.activated.emit(self.name)
            event.accept()
            return
        super().keyPressEvent(event)


class _DashedDivider(QWidget):
    """弹窗内 3D 与 4D 去噪算法之间的水平虚线分隔线。"""

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setObjectName("denoise_4d_divider")
        self.setFixedHeight(14)
        self.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)

    def paintEvent(self, _event):
        painter = QPainter(self)
        painter.setRenderHint(QPainter.Antialiasing)
        pen = QPen(QColor(theme.TEXT_3), 1.0, Qt.DashLine)
        pen.setDashPattern([4.0, 4.0])
        painter.setPen(pen)
        y = self.height() / 2.0
        painter.drawLine(QPointF(2.0, y), QPointF(max(2.0, self.width() - 2.0), y))


class _ReliefIconButton(QAbstractButton):
    """去文字化立体浮雕小图标按钮（无焦点框，支持待更新强调色高亮态）。"""

    def __init__(self, icon_kind: str, parent=None):
        super().__init__(parent)
        self.icon_kind = str(icon_kind)
        self._hovered = False
        self._alert = False
        self.setText("")
        self.setFixedSize(20, 20)
        self.setFocusPolicy(Qt.NoFocus)
        self.setCursor(Qt.PointingHandCursor)
        self.setAttribute(Qt.WA_Hover, True)

    def set_alert(self, alert: bool) -> None:
        flag = bool(alert)
        if flag == self._alert:
            return
        self._alert = flag
        self.setProperty("alert", flag)
        self.update()

    def is_alert(self) -> bool:
        return self._alert

    def enterEvent(self, event):
        self._hovered = True
        self.update()
        super().enterEvent(event)

    def leaveEvent(self, event):
        self._hovered = False
        self.update()
        super().leaveEvent(event)

    def sizeHint(self):
        return QSize(20, 20)

    def paintEvent(self, _event):
        painter = QPainter(self)
        painter.setRenderHint(QPainter.Antialiasing)
        enabled = self.isEnabled()
        pressed = self.isDown() and enabled

        rect = QRectF(1.0, 1.0, self.width() - 2.0, self.height() - 2.6)
        if self._alert and enabled:
            fill = QColor(theme.ACCENT)
            if self._hovered and not pressed:
                fill = fill.lighter(112)
            border = fill.darker(120)
            icon_color = QColor(theme.ACCENT_ON)
        elif not enabled:
            fill = QColor(theme.BG_2)
            fill.setAlpha(185)
            border = QColor(theme.BORDER_HEX)
            icon_color = QColor(theme.TEXT_3)
            icon_color.setAlpha(115)
        else:
            fill = QColor(theme.BG_4 if self._hovered else theme.BG_3)
            border = QColor(theme.TEXT_3 if self._hovered else theme.BORDER_HEX)
            icon_color = QColor(theme.TEXT_1 if self._hovered else theme.TEXT_2)

        paint_raised_rect(
            painter,
            rect,
            5.0,
            fill,
            border,
            pressed=pressed,
            shadow=enabled,
        )

        # 绘制居中去文字化矢量图标（按下时微沉 0.6px 增强立体反馈）
        cx = rect.center().x()
        cy = rect.center().y() + (0.6 if pressed else 0.0)
        pen = QPen(icon_color, 1.45, Qt.SolidLine, Qt.RoundCap, Qt.RoundJoin)
        painter.setPen(pen)
        painter.setBrush(Qt.NoBrush)

        if self.icon_kind == "up":
            # 向上查询父页：精致箭头
            path = QPainterPath()
            path.moveTo(cx, cy + 3.4)
            path.lineTo(cx, cy - 3.4)
            path.moveTo(cx - 3.0, cy - 0.6)
            path.lineTo(cx, cy - 3.6)
            path.lineTo(cx + 3.0, cy - 0.6)
            painter.drawPath(path)
        elif self.icon_kind == "down":
            # 向下返回至本页：精致向下箭头
            path = QPainterPath()
            path.moveTo(cx, cy - 3.4)
            path.lineTo(cx, cy + 3.4)
            path.moveTo(cx - 3.0, cy + 0.6)
            path.lineTo(cx, cy + 3.6)
            path.lineTo(cx + 3.0, cy + 0.6)
            painter.drawPath(path)
        else:
            # 同步更新图标：环形刷新弧 + 箭头
            r = 3.9
            arc_rect = QRectF(cx - r, cy - r, 2.0 * r, 2.0 * r)
            painter.drawArc(arc_rect, 35 * 16, 285 * 16)
            # 弧线末端小箭头（右上）
            tip = QPointF(cx + r * 0.82, cy - r * 0.56)
            arrow = QPainterPath()
            arrow.moveTo(tip.x() - 2.3, tip.y() - 0.3)
            arrow.lineTo(tip.x(), tip.y())
            arrow.lineTo(tip.x() - 0.2, tip.y() - 2.3)
            painter.drawPath(arrow)

        # 待更新高亮态：右上角精致 4px 状态圆点（无任何文字）
        if self._alert and enabled:
            dot_center = QPointF(rect.right() - 2.2, rect.top() + 2.2)
            painter.setPen(QPen(QColor(theme.BG_2), 0.9))
            painter.setBrush(QColor(theme.ACCENT_ON))
            painter.drawEllipse(dot_center, 2.0, 2.0)


class _MethodPopup(QFrame):
    method_selected = pyqtSignal(str)

    def __init__(self, parent=None, *, catalog=None):
        super().__init__(parent, Qt.Popup | Qt.FramelessWindowHint)
        self._catalog = catalog if catalog is not None else _default_catalog()
        self._page_dim = "3d"
        self._has_4d = False
        self.setObjectName("denoise_method_popup")
        self.setAccessibleName("添加去噪步骤")
        outer = QVBoxLayout(self)
        outer.setContentsMargins(12, 13, 12, 12)
        outer.setSpacing(5)
        title = QLabel("添加去噪步骤")
        title.setObjectName("denoise_popup_title")
        outer.addWidget(title)
        subtitle = QLabel("同一算法可重复添加，每个节点保留独立参数")
        subtitle.setObjectName("denoise_popup_subtitle")
        subtitle.setWordWrap(True)
        outer.addWidget(subtitle)
        self.scroll = QScrollArea(self)
        self.scroll.setObjectName("denoise_method_scroll")
        self.scroll.setWidgetResizable(True)
        self.scroll.setFrameShape(QFrame.NoFrame)
        self.scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.content = QWidget()
        self.content_layout = QVBoxLayout(self.content)
        self.content_layout.setContentsMargins(0, 6, 0, 0)
        self.content_layout.setSpacing(6)
        self.grid = QGridLayout()
        self.grid.setContentsMargins(0, 0, 0, 0)
        self.grid.setHorizontalSpacing(8)
        self.grid.setVerticalSpacing(8)
        self.content_layout.addLayout(self.grid)
        self.divider_widget = _DashedDivider(self.content)
        self.divider_widget.setVisible(False)
        self.content_layout.addWidget(self.divider_widget)
        self.grid_4d = QGridLayout()
        self.grid_4d.setContentsMargins(0, 0, 0, 0)
        self.grid_4d.setHorizontalSpacing(8)
        self.grid_4d.setVerticalSpacing(8)
        self.content_layout.addLayout(self.grid_4d)
        self.content_layout.addStretch(1)
        self.choices = []
        self.primary_choices = []
        self.extra_4d_choices = []
        self._columns = 0
        self.refresh_methods()
        self.scroll.setWidget(self.content)
        outer.addWidget(self.scroll, 1)
        self.apply_theme()

    def set_context(self, page_dim: str = "3d", *, has_4d: bool = False):
        dim = str(page_dim or "3d").strip().lower()
        flag_4d = bool(has_4d)
        if dim == self._page_dim and flag_4d == self._has_4d:
            return
        self._page_dim = dim
        self._has_4d = flag_4d
        self.refresh_methods()

    def has_4d_divider(self) -> bool:
        return bool(self.extra_4d_choices) and self.divider_widget.isVisibleTo(self.content)

    def refresh_methods(self):
        for old in self.primary_choices:
            self.grid.removeWidget(old)
            old.setParent(None)
            old.deleteLater()
        for old in self.extra_4d_choices:
            self.grid_4d.removeWidget(old)
            old.setParent(None)
            old.deleteLater()
        self.primary_choices = []
        self.extra_4d_choices = []
        self.choices = []

        primary_entries, extra_4d_entries = self._catalog.grouped_methods_for_page(
            self._page_dim, has_4d=self._has_4d, available_only=False
        )
        for entry in primary_entries:
            choice = _MethodChoice(entry)
            choice.activated.connect(self._select)
            self.primary_choices.append(choice)
        for entry in extra_4d_entries:
            choice = _MethodChoice(entry)
            choice.activated.connect(self._select)
            self.extra_4d_choices.append(choice)
        self.choices = list(self.primary_choices) + list(self.extra_4d_choices)
        self.divider_widget.setVisible(bool(self.primary_choices and self.extra_4d_choices))
        cols = self._columns or 2
        self._columns = 0
        self._set_columns(cols)

    def _set_columns(self, columns):
        if columns == self._columns:
            return
        self._columns = columns
        for choice in self.primary_choices:
            self.grid.removeWidget(choice)
        for index, choice in enumerate(self.primary_choices):
            self.grid.addWidget(choice, index // columns, index % columns)
        for choice in self.extra_4d_choices:
            self.grid_4d.removeWidget(choice)
        for index, choice in enumerate(self.extra_4d_choices):
            self.grid_4d.addWidget(choice, index // columns, index % columns)
        for column in range(2):
            self.grid.setColumnStretch(column, 1 if column < columns else 0)
            self.grid_4d.setColumnStretch(column, 1 if column < columns else 0)

    def _select(self, name):
        self.close()
        self.method_selected.emit(name)

    def present(self, anchor):
        self.refresh_methods()
        self.apply_theme()
        origin = anchor.mapToGlobal(QPoint(0, 0))
        screen = QApplication.screenAt(origin) or anchor.screen()
        available = screen.availableGeometry() if screen is not None else QRect(0, 0, 1920, 1080)
        width = min(462, max(300, available.width() - 16))
        columns = 2 if width >= 410 else 1
        self._set_columns(columns)
        primary_rows = max(1, math.ceil(len(self.primary_choices) / columns)) if self.primary_choices else 0
        extra_rows = math.ceil(len(self.extra_4d_choices) / columns) if self.extra_4d_choices else 0
        divider_h = 26 if (primary_rows and extra_rows) else 0
        content_height = max(1, primary_rows + extra_rows) * 72 + divider_h + 104
        height = min(content_height, max(240, available.height() - 24), 480)
        x = max(available.left() + 8, min(origin.x(), available.right() - width - 7))
        below = origin.y() + anchor.height() + 6
        if below + height <= available.bottom() - 6:
            y = below
        else:
            y = max(available.top() + 8, origin.y() - height - 6)
        self.resize(width, height)
        self.move(x, y)
        self.show()
        self.raise_()
        self.setFocus(Qt.PopupFocusReason)

    def apply_theme(self):
        bg2 = theme._qss_color("BG_2")
        bg3 = theme._qss_color("BG_3")
        bg4 = theme._qss_color("BG_4")
        bord = theme._qss_color("BORDER_HEX")
        t1 = theme._qss_color("TEXT_1")
        t2 = theme._qss_color("TEXT_2")
        t3 = theme._qss_color("TEXT_3")
        theme.set_stylesheet_if_changed(self, f"""
            QFrame#denoise_method_popup {{ background: {bg3}; border: 1px solid {bord}; border-radius: 10px; }}
            QLabel#denoise_popup_title {{ color: {t1}; font-size: 14px; font-weight: 600; }}
            QLabel#denoise_popup_subtitle {{ color: {t2}; font-size: 11px; }}
            QScrollArea#denoise_method_scroll, QScrollArea#denoise_method_scroll > QWidget > QWidget {{ background: transparent; border: none; }}
            QFrame#denoise_method_choice {{ background: {bg2}; border: 1px solid {bord}; border-radius: 7px; }}
            QFrame#denoise_method_choice:hover {{ background: {bg4}; border-color: {t3}; }}
            QLabel#denoise_method_badge {{ background: {bg4}; color: {t1}; border: 1px solid {bord}; border-radius: 6px; font-family: {theme.FONT_MONO}; font-size: 11px; font-weight: 600; }}
            QLabel#denoise_method_title {{ color: {t1}; font-size: 12px; font-weight: 600; background: transparent; border: none; }}
            QLabel#denoise_method_description {{ color: {t2}; font-size: 10px; background: transparent; border: none; }}
            {theme.scrollbar_qss()}
        """)


class _ParameterDialog(QDialog):
    edited = pyqtSignal(str)
    committed = pyqtSignal(str, object)

    def __init__(self, node, position, parent=None, *, entry=None, revision=0, read_only=False):
        super().__init__(parent, Qt.Window | Qt.WindowCloseButtonHint | Qt.WindowTitleHint)
        self.node_id = node["id"]
        self.entry = entry
        self._read_only = bool(read_only)
        self.method_id = entry.method_id if entry is not None else str(node.get("method_id") or node.get("label") or "")
        self.param_version = entry.param_version if entry is not None else str(node.get("param_version") or "1")
        self.provider_plugin_id = entry.owner_plugin_id if entry is not None else str(node.get("provider_plugin_id") or "")
        self.editor_revision = int(revision)
        self._stale = False
        self._loading = False
        self._dirty = False
        self._controls = {}
        self._specs = {}
        self._custom_editor = None
        self._custom_fallback_error = ""
        self._last_draft = deepcopy(dict(node.get("params") or {}))
        self.setModal(False)
        self.setAttribute(Qt.WA_DeleteOnClose, False)
        self.setMinimumSize(360, 210)
        self.resize(430, 240)
        display_label = entry.display_name if entry is not None else str(node.get("label") or self.method_id)
        self.setWindowTitle(f"{display_label} · 去噪参数")
        self.setAccessibleName(f"{display_label} 参数")

        outer = QVBoxLayout(self)
        outer.setContentsMargins(18, 16, 18, 14)
        outer.setSpacing(10)
        header = QHBoxLayout()
        self._header_layout = header
        header.setSpacing(10)
        if entry is not None:
            badge, english = entry.badge, entry.english_name
        elif node["label"] in _METHOD_DETAILS:
            badge, english, _desc = _METHOD_DETAILS[node["label"]]
        else:
            badge, english = "EXT", self.provider_plugin_id or "Missing"
        self._english_label = english
        badge_label = QLabel(badge)
        badge_label.setObjectName("denoise_dialog_badge")
        badge_label.setAlignment(Qt.AlignCenter)
        badge_label.setFixedSize(40, 40)
        header.addWidget(badge_label)
        title_layout = QVBoxLayout()
        title_layout.setSpacing(2)
        self.title = QLabel(display_label)
        self.title.setObjectName("denoise_dialog_title")
        title_layout.addWidget(self.title)
        self.subtitle = QLabel(f"节点 {position + 1:02d} · {english}")
        self.subtitle.setObjectName("denoise_dialog_subtitle")
        title_layout.addWidget(self.subtitle)
        header.addLayout(title_layout, 1)
        outer.addLayout(header)

        self.scroll = QScrollArea(self)
        self.scroll.setObjectName("denoise_dialog_scroll")
        self.scroll.setWidgetResizable(True)
        self.scroll.setFrameShape(QFrame.NoFrame)
        self.scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        content = QWidget()
        self.form = QVBoxLayout(content)
        self.form.setContentsMargins(0, 3, 3, 3)
        self.form.setSpacing(12)

        # 1) 优先尝试插件自定义编辑器；初始化失败时若有字段定义则回退自动表单，否则保留原参数提示修复
        used_custom = False
        if entry is not None and callable(entry.custom_editor_factory):
            try:
                editor_ctx = ParameterEditorContext(
                    node_id=self.node_id,
                    method_id=self.method_id,
                    revision=self.editor_revision,
                    params=deepcopy(dict(node.get("params") or {})),
                    schema=entry.schema,
                    on_draft_changed=self._on_custom_draft_changed,
                    on_commit=self._on_custom_commit,
                )
                custom = entry.custom_editor_factory(content, editor_ctx)
                widget = custom.widget() if custom is not None and hasattr(custom, "widget") else None
                if widget is None:
                    raise RuntimeError("自定义编辑器未返回有效控件")
                self._custom_editor = custom
                self.form.addWidget(widget)
                used_custom = True
            except Exception as exc:
                self._custom_editor = None
                self._custom_fallback_error = str(exc)

        if not used_custom:
            if self._custom_fallback_error:
                warn = QLabel(f"自定义编辑器初始化失败（{self._custom_fallback_error}），已回退到通用参数表单。")
                warn.setObjectName("denoise_field_hint")
                warn.setWordWrap(True)
                self.form.addWidget(warn)
            field_specs = self._resolve_field_specs(node)
            if field_specs:
                for spec in field_specs:
                    self._add_parameter(spec, (node.get("params") or {}).get(spec["key"], spec.get("default")))
            else:
                placeholder = QLabel("该算法的提供插件当前未加载或未声明可编辑字段，已保留原始参数以供复现。")
                placeholder.setObjectName("denoise_field_hint")
                placeholder.setWordWrap(True)
                self.form.addWidget(placeholder)

        self.form.addStretch(1)
        self.scroll.setWidget(content)
        outer.addWidget(self.scroll, 1)

        footer = QHBoxLayout()
        self._footer_layout = footer
        footer.setSpacing(7)
        self.auto_dot = QLabel("●")
        self.auto_dot.setObjectName("denoise_dialog_auto_dot")
        footer.addWidget(self.auto_dot)
        self.auto_status = QLabel("修改即自动生效")
        self.auto_status.setObjectName("denoise_dialog_auto_status")
        self.auto_status.setWordWrap(True)
        footer.addWidget(self.auto_status, 1)
        outer.addLayout(footer)
        hint = QLabel("数值停顿后生效 · Enter 或离开输入框立即生效")
        self._input_hint = hint
        hint.setObjectName("denoise_dialog_hint")
        hint.setWordWrap(True)
        outer.addWidget(hint)

        self._debounce = QTimer(self)
        self._debounce.setSingleShot(True)
        self._debounce.setInterval(_DEBOUNCE_MS)
        self._debounce.timeout.connect(self._commit_now)
        self._sync_constraints()
        self.apply_theme()
        self.resize(430, self.sizeHint().height())

    def _resolve_field_specs(self, node):
        if self.entry is not None and self.entry.schema.fields:
            return [field.to_dict() for field in self.entry.schema.fields]
        label = node.get("label")
        if label in _METHOD_DETAILS:
            return _parameter_specs(label)
        return []

    def _on_custom_draft_changed(self, draft):
        if self._stale or self._loading:
            return
        if isinstance(draft, Mapping):
            self._last_draft = deepcopy(dict(draft))
        self._dirty = True
        self.set_auto_status("pending", "正在等待输入完成…")
        self.edited.emit(self.node_id)

    def _on_custom_commit(self, params):
        if self._stale or self._loading:
            return
        if not isinstance(params, Mapping):
            return
        raw = deepcopy(dict(params))
        if self.entry is not None:
            checked = self.entry.schema.validate(raw)
            if not checked.ok:
                self.set_auto_status("error", checked.error_message)
                return
            raw = checked.params
        self._last_draft = deepcopy(raw)
        self._dirty = False
        self._debounce.stop()
        self.set_auto_status("pending", "参数已更新 · 等待重新计算")
        self.committed.emit(self.node_id, raw)

    def collect_draft(self):
        if self._custom_editor is not None:
            try:
                draft = self._custom_editor.draft_params()
                if isinstance(draft, Mapping):
                    return deepcopy(dict(draft))
            except Exception:
                pass
            return deepcopy(self._last_draft)
        if self._controls:
            return deepcopy(self._values())
        return deepcopy(self._last_draft)

    def dispose_for_reload(self):
        """插件重载/停用前销毁旧编辑器：收集可恢复草稿、断开信号并封口，拒绝任何迟到提交。"""
        draft = self.collect_draft()
        self._stale = True
        self._dirty = False
        self._debounce.stop()
        if self._custom_editor is not None:
            try:
                self._custom_editor.dispose()
            except Exception:
                pass
            self._custom_editor = None
        self.close()
        self.deleteLater()
        return {
            "node_id": self.node_id,
            "method_id": self.method_id,
            "param_version": self.param_version,
            "params": draft,
        }

    def _preferred_height(self):
        self.form.activate()
        margins = self.layout().contentsMargins()
        chrome_height = (
            margins.top() + margins.bottom()
            + 3 * self.layout().spacing()
            + self._header_layout.sizeHint().height()
            + self._footer_layout.sizeHint().height()
            + self._input_hint.sizeHint().height()
            + 2 * self.scroll.frameWidth()
        )
        return max(210, chrome_height + self.form.sizeHint().height())

    def sizeHint(self):
        return QSize(430, min(540, self._preferred_height()))

    def _add_parameter(self, spec, value):
        key = spec["key"]
        self._specs[key] = spec
        row = QWidget()
        row_layout = QVBoxLayout(row)
        row_layout.setContentsMargins(0, 0, 0, 0)
        row_layout.setSpacing(4)
        top = QHBoxLayout()
        top.setSpacing(12)
        label = QLabel(spec["label"])
        label.setObjectName("denoise_field_label")
        top.addWidget(label, 1)
        if spec["kind"] == "choice":
            control = QComboBox()
            control.setObjectName("denoise_parameter_input")
            control.setMinimumHeight(32)
            control.setMinimumWidth(152)
            for display, option_value in spec["options"]:
                control.addItem(display, option_value)
            index = control.findData(value)
            if index < 0:
                index = control.findText(str(value))
            control.setCurrentIndex(max(0, index))
            control.currentIndexChanged.connect(self._option_edited)
        elif spec["kind"] == "bool":
            control = QCheckBox()
            control.setObjectName("denoise_parameter_input")
            control.setChecked(bool(value))
            control.stateChanged.connect(self._option_edited)
        elif spec["kind"] == "string":
            control = QLineEdit()
            control.setObjectName("denoise_parameter_input")
            control.setText(str(value if value is not None else ""))
            control.setMinimumHeight(32)
            control.setFixedWidth(152)
            control.textEdited.connect(self._numeric_edited)
            control.editingFinished.connect(self._commit_now)
        elif spec["kind"] == "float":
            control = _PrecisionDoubleSpinBox()
            control.setDecimals(6)
            control.setRange(float(spec.get("min", -1e9)), float(spec.get("max", 1e9)))
            control.setSingleStep(float(spec.get("step") or 0.1))
            control.setValue(float(value if value is not None else 0.0))
        else:
            control = QSpinBox()
            control.setRange(int(spec.get("min", -1000000)), int(spec.get("max", 1000000)))
            control.setSingleStep(int(spec.get("step") or 1))
            control.setValue(int(value if value is not None else 0))
        if spec["kind"] in ("float", "int"):
            control.setObjectName("denoise_parameter_input")
            control.setButtonSymbols(QAbstractSpinBox.NoButtons)
            control.setKeyboardTracking(True)
            control.setAccelerated(True)
            control.setAlignment(Qt.AlignRight)
            control.setFixedWidth(132)
            control.setMinimumHeight(32)
            control.setAccessibleName(spec["label"])
            control.valueChanged.connect(self._numeric_edited)
            control.lineEdit().textEdited.connect(self._numeric_edited)
            control.editingFinished.connect(self._commit_now)
        top.addWidget(control)
        row_layout.addLayout(top)
        hint = QLabel(spec["hint"])
        hint.setObjectName("denoise_field_hint")
        hint.setWordWrap(True)
        row_layout.addWidget(hint)
        self.form.addWidget(row)
        self._controls[key] = control
        control.setToolTip(spec["hint"])

    def _numeric_edited(self, *_args):
        if self._loading:
            return
        self._dirty = True
        self._sync_constraints()
        self._debounce.start()
        self.set_auto_status("pending", "正在等待输入完成…")
        self.edited.emit(self.node_id)

    def _option_edited(self, *_args):
        if self._loading:
            return
        self._dirty = True
        self._debounce.stop()
        self._commit_now()

    def _sync_constraints(self):
        if "window_length" not in self._controls:
            return
        window = self._controls["window_length"].value()
        polyorder = self._controls.get("polyorder")
        if polyorder is not None:
            maximum = min(config.MAX_SG_POLYORDER, max(0, int(window) - 1))
            with QSignalBlocker(polyorder):
                polyorder.setMaximum(maximum)

    def _values(self):
        values = {}
        for key, control in self._controls.items():
            spec = self._specs[key]
            if spec["kind"] == "choice":
                values[key] = control.currentData()
            elif spec["kind"] == "bool":
                values[key] = bool(control.isChecked())
            elif spec["kind"] == "string":
                values[key] = str(control.text())
            elif spec["kind"] == "float":
                values[key] = float(control.value())
            else:
                value = int(control.value())
                if spec.get("odd") and value % 2 == 0:
                    value += 1
                maximum = int(control.maximum())
                if value > maximum:
                    value = maximum if maximum % 2 else maximum - 1
                values[key] = max(int(control.minimum()), value)
                if value != control.value():
                    with QSignalBlocker(control):
                        control.setValue(values[key])
        return values

    def _commit_now(self):
        if self._read_only or self._stale or self._loading or not self._dirty:
            self._debounce.stop()
            return
        self._debounce.stop()
        self._sync_constraints()
        if self._custom_editor is not None:
            values = self.collect_draft()
        else:
            values = self._values()
        if self.entry is not None and not self.entry.is_builtin:
            checked = self.entry.schema.validate(values)
            if not checked.ok:
                self.set_auto_status("error", checked.error_message)
                return
            values = checked.params
        self._last_draft = deepcopy(values)
        self._dirty = False
        self.set_auto_status("pending", "参数已更新 · 等待重新计算")
        self.committed.emit(self.node_id, deepcopy(values))

    def sync_node(self, node, position):
        self._debounce.stop()
        self._loading = True
        try:
            self.subtitle.setText(f"节点 {position + 1:02d} · {self._english_label}")
            if self._custom_editor is not None:
                try:
                    self._custom_editor.load_params(
                        deepcopy(dict(node.get("params") or {})), revision=self.editor_revision
                    )
                except Exception:
                    pass
            else:
                for key, control in self._controls.items():
                    value = (node.get("params") or {}).get(key)
                    with QSignalBlocker(control):
                        if isinstance(control, QComboBox):
                            index = control.findData(value)
                            if index < 0:
                                index = control.findText(str(value))
                            control.setCurrentIndex(max(0, index))
                        elif isinstance(control, QCheckBox):
                            control.setChecked(bool(value))
                        elif isinstance(control, QLineEdit):
                            control.setText(str(value if value is not None else ""))
                        elif value is not None:
                            control.setValue(value)
            self._last_draft = deepcopy(dict(node.get("params") or {}))
            self._dirty = False
        finally:
            self._loading = False
        self._sync_constraints()

    def set_auto_status(self, state, message=""):
        messages = {
            "idle": "修改即自动生效",
            "pending": "配置已更改 · 等待更新",
            "running": "正在计算 · 可继续编辑",
            "applied": "已应用当前参数",
            "error": "计算失败 · 参数已保留",
        }
        self.auto_status.setText(message if state == "error" and message else messages[state])
        self.auto_dot.setStyleSheet(f"color: {theme.DANGER if state == 'error' else theme.TEXT_3 if state == 'idle' else theme.ACCENT};")

    def apply_theme(self):
        bg1 = theme._qss_color("BG_1")
        bg2 = theme._qss_color("BG_2")
        bg3 = theme._qss_color("BG_3")
        bg4 = theme._qss_color("BG_4")
        bord = theme._qss_color("BORDER_HEX")
        t1 = theme._qss_color("TEXT_1")
        t2 = theme._qss_color("TEXT_2")
        t3 = theme._qss_color("TEXT_3")
        accent = theme._qss_color("ACCENT")
        accent_on = theme._qss_color("ACCENT_ON")
        theme.set_stylesheet_if_changed(self, f"""
            QDialog {{ background: {bg2}; color: {t1}; }}
            QLabel#denoise_dialog_badge {{ background: {bg4}; color: {t1}; border: 1px solid {bord}; border-radius: 7px; font-family: {theme.FONT_MONO}; font-size: 12px; font-weight: 600; }}
            QLabel#denoise_dialog_title {{ color: {t1}; font-size: 16px; font-weight: 600; }}
            QLabel#denoise_dialog_subtitle, QLabel#denoise_dialog_hint {{ color: {t3}; font-size: 10px; }}
            QScrollArea#denoise_dialog_scroll, QScrollArea#denoise_dialog_scroll > QWidget > QWidget {{ background: transparent; border: none; }}
            QLabel#denoise_field_label {{ color: {t1}; font-size: 12px; }}
            QLabel#denoise_field_hint {{ color: {t3}; font-size: 10px; }}
            QLabel#denoise_dialog_auto_status {{ color: {t2}; font-size: 11px; }}
            QDoubleSpinBox#denoise_parameter_input, QSpinBox#denoise_parameter_input, QComboBox#denoise_parameter_input {{ background: {bg1}; color: {t1}; border: 1px solid {bord}; border-radius: 5px; padding: 4px 9px; font-family: {theme.FONT_MONO}; font-size: 11px; selection-background-color: {accent}; selection-color: {accent_on}; }}
            QDoubleSpinBox#denoise_parameter_input:focus, QSpinBox#denoise_parameter_input:focus, QComboBox#denoise_parameter_input:focus {{ border-color: {t2}; }}
            QComboBox#denoise_parameter_input::drop-down {{ border: none; width: 22px; }}
            QComboBox QAbstractItemView {{ background: {bg3}; color: {t1}; border: 1px solid {bord}; selection-background-color: {bg4}; selection-color: {t1}; padding: 4px; }}
            {theme.scrollbar_qss()}
        """)
        theme.set_stylesheet_if_changed(self.auto_dot, f"color: {accent};")

    def closeEvent(self, event):
        if not self._stale:
            self._commit_now()
        super().closeEvent(event)


class _PipelineThemeListener(QObject):
    """让 Qt 在父窗口析构时断开连接，避免延迟销毁时回调已释放的 Python 闭包。"""

    def apply(self, name):
        if not sip.isdeleted(self):
            widget = self.parent()
            if widget is not None and not sip.isdeleted(widget):
                widget.apply_theme(name)

    @pyqtSlot()
    def disconnect_theme(self):
        theme.changed.disconnect(self.apply)


class DenoisePipelineWidget(QWidget):
    pipeline_edited = pyqtSignal()
    pipeline_committed = pyqtSignal()
    ancestor_up_requested = pyqtSignal()
    ancestor_down_requested = pyqtSignal()
    ancestor_sync_requested = pyqtSignal()

    def __init__(self, parent=None, *, catalog=None):
        super().__init__(parent)
        self._catalog = catalog if catalog is not None else _default_catalog()
        self._saved_reload_drafts = {}
        self._editor_revision = 0
        self._page_dim = "3d"
        self._has_4d = False
        self._supported = True
        self._read_only_mode = False
        self._ancestor_count = 0
        self._inspect_level = 0
        self._own_nodes_backup = None
        self.setObjectName("denoise_pipeline")
        self.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Preferred)
        self.setMinimumWidth(0)
        self.setAcceptDrops(True)
        self.setAccessibleName("去噪流水线")
        self._nodes = []
        self._node_cards = {}
        self._parameter_dialogs = {}
        self._execution_state = "idle"
        self._execution_message = ""
        self._drop_card = None
        self._suspend_signals = False

        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(9)
        header = QHBoxLayout()
        header.setSpacing(8)
        self.caption_label = QLabel("按顺序处理 · 自动生效")
        self.caption_label.setObjectName("denoise_caption")
        header.addWidget(self.caption_label, 1)
        self.count_label = QLabel("")
        self.count_label.setObjectName("denoise_count")
        header.addWidget(self.count_label)
        layout.addLayout(header)

        self.flow_host = QWidget()
        self.flow_host.setAcceptDrops(True)
        self.flow_host.installEventFilter(self)
        self.flow_layout = QVBoxLayout(self.flow_host)
        self.flow_layout.setContentsMargins(0, 0, 0, 0)
        self.flow_layout.setSpacing(0)
        layout.addWidget(self.flow_host)

        self.add_button = QPushButton("＋  添加去噪步骤")
        self.add_button.setObjectName("denoise_add")
        self.add_button.setMinimumHeight(38)
        self.add_button.setCursor(Qt.PointingHandCursor)
        self.add_button.setAccessibleName("添加去噪步骤")
        self.add_button.clicked.connect(self._present_method_popup)
        layout.addWidget(self.add_button)

        status_row = QHBoxLayout()
        status_row.setSpacing(6)
        self.status_indicator = _StatusIndicator(self)
        status_row.addWidget(self.status_indicator)
        self.status_label = _ElidedLabel("修改后自动更新")
        self.status_label.setObjectName("denoise_status")
        status_row.addWidget(self.status_label, 1)

        # 右侧向右对齐：三个去文字化立体小图标按钮（向上查父页 / 向下返回 / 同步更新）
        self.ancestor_controls_host = QWidget(self)
        self.ancestor_controls_host.setObjectName("denoise_ancestor_controls")
        anc_layout = QHBoxLayout(self.ancestor_controls_host)
        anc_layout.setContentsMargins(0, 0, 0, 0)
        anc_layout.setSpacing(4)
        self.ancestor_up_button = _ReliefIconButton("up", self.ancestor_controls_host)
        self.ancestor_up_button.setObjectName("denoise_ancestor_up")
        self.ancestor_up_button.setAccessibleName("查看父页去噪流水线")
        self.ancestor_up_button.setToolTip("查看上一级父页去噪流水线")
        self.ancestor_up_button.clicked.connect(self.ancestor_up_requested.emit)
        self.ancestor_down_button = _ReliefIconButton("down", self.ancestor_controls_host)
        self.ancestor_down_button.setObjectName("denoise_ancestor_down")
        self.ancestor_down_button.setAccessibleName("返回下一级去噪流水线")
        self.ancestor_down_button.setToolTip("返回下一级流水线（最多到本页）")
        self.ancestor_down_button.clicked.connect(self.ancestor_down_requested.emit)
        self.ancestor_sync_button = _ReliefIconButton("sync", self.ancestor_controls_host)
        self.ancestor_sync_button.setObjectName("denoise_ancestor_sync")
        self.ancestor_sync_button.setAccessibleName("同步更新父页去噪流水线")
        self.ancestor_sync_button.setToolTip("父页去噪已是最新")
        self.ancestor_sync_button.clicked.connect(self.ancestor_sync_requested.emit)
        anc_layout.addWidget(self.ancestor_up_button)
        anc_layout.addWidget(self.ancestor_down_button)
        anc_layout.addWidget(self.ancestor_sync_button)
        self.ancestor_controls_host.setVisible(False)
        status_row.addWidget(self.ancestor_controls_host, 0, Qt.AlignRight | Qt.AlignVCenter)
        layout.addLayout(status_row)

        self.error_panel = QFrame()
        self.error_panel.setObjectName("denoise_error")
        self.error_panel.setVisible(False)
        error_layout = QHBoxLayout(self.error_panel)
        error_layout.setContentsMargins(10, 8, 10, 8)
        error_layout.setSpacing(8)
        error_badge = QLabel("!")
        error_badge.setObjectName("denoise_error_badge")
        error_badge.setAlignment(Qt.AlignCenter)
        error_badge.setFixedSize(18, 18)
        error_layout.addWidget(error_badge, 0, Qt.AlignTop)
        self.error_label = QLabel()
        self.error_label.setObjectName("denoise_error_label")
        self.error_label.setWordWrap(True)
        error_layout.addWidget(self.error_label, 1)
        layout.addWidget(self.error_panel)

        self.method_popup = _MethodPopup(self, catalog=self._catalog)
        self.method_popup.method_selected.connect(self._add_node)
        listener = _PipelineThemeListener(self)
        self._theme_listener = listener.apply
        theme.changed.connect(self._theme_listener)
        self.destroyed.connect(listener.disconnect_theme)
        self._rebuild()
        self.apply_theme()

    def set_page_context(self, page_dim: str = "3d", *, has_4d: bool = False, supported: bool = True):
        """更新当前聚焦页面的维度上下文（3D/2D/1D）与支持状态。"""
        self._page_dim = str(page_dim or "3d").strip().lower()
        self._has_4d = bool(has_4d)
        self._supported = bool(supported)
        self.method_popup.set_context(self._page_dim if self._supported else "3d", has_4d=self._has_4d)
        self._sync_interaction_enabled()

    def set_ancestor_controls(
        self,
        *,
        ancestor_count: int = 0,
        inspect_level: int = 0,
        has_updates: bool = False,
        inspected_title: str = "",
        inspected_nodes=None,
    ):
        """刷新祖先谱系查询/更新图标按钮及祖先只读预览模式。"""
        self._ancestor_count = max(0, int(ancestor_count or 0))
        self._inspect_level = max(0, min(self._ancestor_count, int(inspect_level or 0)))
        has_ancestors = self._ancestor_count > 0 and self._supported
        self.ancestor_controls_host.setVisible(has_ancestors)
        self.ancestor_up_button.setEnabled(has_ancestors and self._inspect_level < self._ancestor_count)
        self.ancestor_down_button.setEnabled(has_ancestors and self._inspect_level > 0)
        needs_sync = has_ancestors and bool(has_updates)
        self.ancestor_sync_button.setEnabled(needs_sync)
        self.ancestor_sync_button.set_alert(needs_sync)
        self.ancestor_sync_button.setToolTip(
            "父页去噪已变化，点击同步更新本级及所有上级" if needs_sync else "父页去噪已是最新"
        )
        if self._inspect_level == 0:
            self._read_only_mode = False
            self.caption_label.setText("按顺序处理 · 自动生效")
            if self._own_nodes_backup is not None:
                restored = deepcopy(self._own_nodes_backup)
                self._own_nodes_backup = None
                self._close_all_dialogs()
                self._nodes = restored
                self._rebuild()
        else:
            if self._own_nodes_backup is None:
                self._own_nodes_backup = deepcopy(self._nodes)
            self._read_only_mode = True
            level_tag = "父页" if self._inspect_level == 1 else f"第 {self._inspect_level} 级父页"
            label_title = f" · {inspected_title}" if inspected_title else ""
            self.caption_label.setText(f"{level_tag}{label_title}（锁定）")
            if inspected_nodes is not None:
                self._close_all_dialogs()
                self._nodes = _normalize_nodes(inspected_nodes, catalog=self._catalog)
                self._rebuild()
        self._sync_interaction_enabled()

    def _sync_interaction_enabled(self):
        editable = bool(self._supported and not self._read_only_mode)
        self.add_button.setEnabled(editable)
        self.add_button.setVisible(not self._read_only_mode)
        self.setAcceptDrops(editable)
        self.flow_host.setAcceptDrops(editable)
        for row in self._node_rows():
            row.card.more.setEnabled(editable)
            row.card.more.setVisible(editable)
            row.card.grip.setVisible(editable)
            row.card.setAcceptDrops(editable)
            row.rail.dot.setEnabled(editable)

    def _disconnect_theme(self, *_args):
        theme.changed.disconnect(self._theme_listener)

    def _entry_for_node(self, node):
        if not isinstance(node, Mapping):
            return None
        mid = str(node.get("method_id") or "").strip()
        if mid:
            entry = self._catalog.get_method(mid)
            if entry is not None:
                return entry
        return self._catalog.get_method(node.get("label"))

    def handle_catalog_changed(self, event=None):
        """扩展算法目录变化（安装/重载/停用）时，安全释放旧编辑器并按兼容版本恢复草稿。"""
        self._editor_revision += 1
        event = dict(event or {}) if isinstance(event, Mapping) else {}
        action = str(event.get("action") or "")
        changed_cid = str(event.get("contribution_id") or "")
        for node_id in list(self._parameter_dialogs):
            dialog = self._parameter_dialogs.get(node_id)
            if dialog is None:
                continue
            entry = self._entry_for_node(self._node(node_id))
            affected = (
                (changed_cid and dialog.method_id == changed_cid)
                or (entry is None)
                or (not entry.available)
                or (dialog.entry is not None and not dialog.entry.is_builtin)
            )
            if affected:
                self._parameter_dialogs.pop(node_id, None)
                saved = dialog.dispose_for_reload()
                if saved.get("node_id"):
                    self._saved_reload_drafts[saved["node_id"]] = saved
        # 若重载后算法重新可用且参数版本兼容，恢复收集的草稿
        if action in ("contribution_registered", "point_defined") and self._saved_reload_drafts:
            for node_id in list(self._saved_reload_drafts):
                draft_info = self._saved_reload_drafts[node_id]
                node = self._node(node_id)
                if node is None:
                    self._saved_reload_drafts.pop(node_id, None)
                    continue
                entry = self._entry_for_node(node)
                if entry is not None and entry.available and entry.param_version == draft_info.get("param_version"):
                    checked = entry.schema.validate(draft_info.get("params") or {})
                    if checked.ok:
                        node["params"] = deepcopy(checked.params)
                    self._saved_reload_drafts.pop(node_id, None)
        self.method_popup.refresh_methods()
        self._rebuild()

    def get_denoise_settings(self):
        return [
            {
                "id": node["id"],
                "label": node["label"],
                "method_id": node.get("method_id", ""),
                "params": deepcopy(node["params"]),
            }
            for node in self._nodes if node["enabled"]
        ]

    def export_state(self):
        return {"nodes": deepcopy(self._nodes)}

    def restore_state(self, state, block_signals=True):
        state = state if isinstance(state, Mapping) else {}
        legacy_controls = state.get("legacy_controls")
        if "nodes" in state:
            source = state.get("nodes") or []
        elif "methods" in state:
            source = state.get("methods") or []
        else:
            source = [state.get(f"combo_n{index}") for index in range(1, 4)]
        nodes = _normalize_nodes(source, legacy_controls=legacy_controls, catalog=self._catalog)
        self._suspend_signals = bool(block_signals)
        try:
            self._close_all_dialogs()
            self._read_only_mode = False
            self._own_nodes_backup = None
            self._inspect_level = 0
            self.caption_label.setText("按顺序处理 · 自动生效")
            self._nodes = nodes
            self._rebuild()
            self.set_execution_state("idle")
        finally:
            self._suspend_signals = False
        if not block_signals:
            self._mark_pending()
            self.pipeline_edited.emit()
            self.pipeline_committed.emit()

    def set_execution_state(self, state, message=""):
        state = str(state)
        if state not in ("pending", "running", "applied", "error", "idle"):
            raise ValueError(f"未知去噪执行状态：{state!r}")
        self._execution_state = state
        self._execution_message = str(message or "")
        labels = {
            "idle": "修改后自动更新",
            "pending": "配置已更改 · 等待更新",
            "running": "正在计算 · 可继续编辑",
            "applied": "已应用当前流水线",
            "error": "计算失败 · 配置已保留",
        }
        self.status_label.set_full_text(labels[state])
        self.status_indicator.set_state(state)
        self.error_panel.setVisible(state == "error")
        self.error_label.setText(self._execution_message or "去噪计算失败，请调整参数后重试。")
        self.error_label.setToolTip(self.error_label.text())
        for row in self._node_rows():
            row.rail.dot.set_state(state, self._node(row.card.node_id)["enabled"])
        for dialog in self._parameter_dialogs.values():
            dialog.set_auto_status(state, self._execution_message)

    def apply_theme(self, *_args):
        bg1 = theme._qss_color("BG_1")
        bg2 = theme._qss_color("BG_2")
        bg3 = theme._qss_color("BG_3")
        bg4 = theme._qss_color("BG_4")
        bord = theme._qss_color("BORDER_HEX")
        t1 = theme._qss_color("TEXT_1")
        t2 = theme._qss_color("TEXT_2")
        t3 = theme._qss_color("TEXT_3")
        acc_soft = theme._qss_color("ACCENT_SOFT")
        theme.set_stylesheet_if_changed(self, f"""
            QWidget#denoise_pipeline {{ background: transparent; }}
            QLabel#denoise_caption {{ color: {t2}; font-size: 11px; }}
            QLabel#denoise_count {{ color: {t3}; font-family: {theme.FONT_MONO}; font-size: 10px; }}
            QPushButton#denoise_add {{ color: {t2}; background: transparent; border: 1px dashed {bord}; border-radius: 7px; padding: 7px 10px; font-size: 11px; }}
            QPushButton#denoise_add:hover {{ color: {t1}; background: {acc_soft}; border-color: {t3}; }}
            QFrame#denoise_node {{ background: {bg2}; border: 1px solid {bord}; border-radius: 8px; }}
            QFrame#denoise_node:hover {{ background: {bg3}; border-color: {t3}; }}
            QFrame#denoise_node[nodeEnabled="false"] {{ background: {bg1}; border-style: dashed; }}
            QLabel#denoise_node_index {{ color: {t3}; font-family: {theme.FONT_MONO}; font-size: 10px; background: transparent; border: none; }}
            QLabel#denoise_node_title {{ color: {t1}; font-size: 12px; font-weight: 600; background: transparent; border: none; }}
            QLabel#denoise_node_summary {{ color: {t2}; font-family: {theme.FONT_MONO}; font-size: 10px; background: transparent; border: none; }}
            QLabel#denoise_node_hint {{ color: {t3}; font-size: 9px; background: transparent; border: none; }}
            QFrame#denoise_node[nodeEnabled="false"] QLabel {{ color: {t3}; }}
            QToolButton#denoise_node_more {{ color: {t2}; background: transparent; border: none; border-radius: 5px; font-size: 17px; padding-bottom: 3px; }}
            QToolButton#denoise_node_more:hover {{ color: {t1}; background: {bg4}; }}
            QLabel#denoise_status {{ color: {t3}; font-size: 10px; }}
            QFrame#denoise_error {{ background: {theme.DANGER_SOFT}; border: 1px solid {theme.DANGER_BORDER}; border-radius: 6px; }}
            QLabel#denoise_error_badge {{ color: {theme.DANGER}; border: 1px solid {theme.DANGER}; border-radius: 9px; font-size: 11px; font-weight: 600; }}
            QLabel#denoise_error_label {{ color: {theme.DANGER}; font-size: 11px; background: transparent; border: none; }}
        """)
        for dialog in self._parameter_dialogs.values():
            dialog.apply_theme()
        self.ancestor_up_button.update()
        self.ancestor_down_button.update()
        self.ancestor_sync_button.update()
        self.update()

    def sizeHint(self):
        return QSize(300, max(220, super().sizeHint().height()))

    def eventFilter(self, watched, event):
        if watched is self.flow_host:
            if event.type() in (QEvent.DragEnter, QEvent.DragMove):
                if event.mimeData().hasFormat(_MIME_TYPE):
                    event.acceptProposedAction()
                    return True
            elif event.type() == QEvent.Drop and event.mimeData().hasFormat(_MIME_TYPE):
                source = bytes(event.mimeData().data(_MIME_TYPE)).decode("utf-8")
                self._clear_drop_indicator()
                self._drop_node(source, None, after=True)
                event.acceptProposedAction()
                return True
        return super().eventFilter(watched, event)

    def dragEnterEvent(self, event):
        if event.mimeData().hasFormat(_MIME_TYPE):
            event.acceptProposedAction()
            return
        super().dragEnterEvent(event)

    def dropEvent(self, event):
        if event.mimeData().hasFormat(_MIME_TYPE):
            source = bytes(event.mimeData().data(_MIME_TYPE)).decode("utf-8")
            self._drop_node(source, None, after=True)
            event.acceptProposedAction()
            return
        super().dropEvent(event)

    def _node_rows(self):
        return [self.flow_layout.itemAt(index).widget() for index in range(self.flow_layout.count()) if isinstance(self.flow_layout.itemAt(index).widget(), _NodeRow)]

    def _node(self, node_id):
        return next((node for node in self._nodes if node["id"] == node_id), None)

    def _position(self, node_id):
        return next((index for index, node in enumerate(self._nodes) if node["id"] == node_id), -1)

    def _rebuild(self):
        while self.flow_layout.count():
            item = self.flow_layout.takeAt(0)
            widget = item.widget()
            if widget is not None:
                widget.hide()
                widget.setParent(None)
                widget.deleteLater()
        self._node_cards = {}
        if not self._nodes:
            empty_state = _EmptyState(self.flow_host)
            self.flow_layout.addWidget(empty_state)
            empty_state.show()
        for position, node in enumerate(self._nodes):
            row = _NodeRow(node, position, len(self._nodes), self, self.flow_host)
            row.card.activated.connect(self.open_parameter_dialog)
            row.card.more_requested.connect(self._show_node_menu)
            row.rail.dot.set_state(self._execution_state, node["enabled"])
            self.flow_layout.addWidget(row)
            row.show()
            self._node_cards[node["id"]] = row.card
        enabled_count = sum(bool(node["enabled"]) for node in self._nodes)
        if self._nodes:
            self.count_label.setText(f"{len(self._nodes)} 步 · {enabled_count} 启用")
        else:
            self.count_label.setText("0 步")
        self.flow_host.updateGeometry()
        self.updateGeometry()
        self.flow_layout.activate()
        self.layout().activate()
        self._sync_interaction_enabled()

    def _mark_pending(self):
        if self._execution_state != "pending":
            self.set_execution_state("pending")

    def _emit_structure_change(self):
        self._mark_pending()
        self.pipeline_edited.emit()
        if not self._suspend_signals:
            self.pipeline_committed.emit()

    def _present_method_popup(self):
        if self._read_only_mode or not self._supported:
            return
        self.method_popup.present(self.add_button)

    def _add_node(self, name):
        if self._read_only_mode or not self._supported:
            return
        node = _new_node(name, catalog=self._catalog)
        self._nodes.append(node)
        self._rebuild()
        self._emit_structure_change()
        self.open_parameter_dialog(node["id"])

    def _toggle_node(self, node_id):
        if self._read_only_mode or not self._supported:
            return
        node = self._node(node_id)
        if node is None:
            return
        node["enabled"] = not node["enabled"]
        self._rebuild()
        self._emit_structure_change()

    def _duplicate_node(self, node_id):
        if self._read_only_mode or not self._supported:
            return
        position = self._position(node_id)
        if position < 0:
            return
        source = self._nodes[position]
        target_name = source.get("method_id") or source["label"]
        duplicate = _new_node(target_name, source["params"], enabled=source["enabled"], catalog=self._catalog)
        self._nodes.insert(position + 1, duplicate)
        self._rebuild()
        self._emit_structure_change()

    def _reset_node(self, node_id):
        if self._read_only_mode or not self._supported:
            return
        node = self._node(node_id)
        if node is None:
            return
        entry = self._entry_for_node(node)
        if entry is not None:
            node["params"] = entry.schema.defaults()
        else:
            node["params"] = _default_params(node["label"])
        self._sync_dialog(node)
        card = self._node_cards.get(node_id)
        if card is not None:
            card.summary.setText(_parameter_summary(node, catalog=self._catalog))
        self._emit_structure_change()

    def _remove_node(self, node_id):
        if self._read_only_mode or not self._supported:
            return
        position = self._position(node_id)
        if position < 0:
            return
        self._nodes.pop(position)
        dialog = self._parameter_dialogs.pop(node_id, None)
        if dialog is not None:
            dialog._debounce.stop()
            dialog._dirty = False
            dialog.close()
            dialog.deleteLater()
        self._rebuild()
        self._emit_structure_change()

    def _move_to(self, node_id, new_index):
        if self._read_only_mode or not self._supported:
            return
        old_index = self._position(node_id)
        if old_index < 0:
            return
        new_index = max(0, min(len(self._nodes) - 1, int(new_index)))
        if old_index == new_index:
            return
        node = self._nodes.pop(old_index)
        self._nodes.insert(new_index, node)
        self._rebuild()
        self._sync_dialog_positions()
        self._emit_structure_change()

    def _drop_node(self, source_id, target_id, after):
        if self._read_only_mode or not self._supported:
            return
        source_index = self._position(source_id)
        if source_index < 0 or source_id == target_id and target_id is not None:
            return
        previous_order = [item["id"] for item in self._nodes]
        node = self._nodes.pop(source_index)
        if target_id is None:
            new_index = len(self._nodes)
        else:
            target_index = self._position(target_id)
            if target_index < 0:
                self._nodes.insert(source_index, node)
                return
            new_index = target_index + (1 if after else 0)
        self._nodes.insert(new_index, node)
        if [item["id"] for item in self._nodes] == previous_order:
            return
        self._rebuild()
        self._sync_dialog_positions()
        self._emit_structure_change()

    def _show_drop_indicator(self, card, edge):
        if self._drop_card is not None and self._drop_card is not card:
            self._drop_card.set_drop_edge(None)
        self._drop_card = card
        card.set_drop_edge(edge)

    def _clear_drop_indicator(self):
        if self._drop_card is not None:
            self._drop_card.set_drop_edge(None)
            self._drop_card = None

    def _show_node_menu(self, node_id, anchor):
        node = self._node(node_id)
        if node is None:
            return
        position = self._position(node_id)
        menu = QMenu(self)
        menu.setStyleSheet(theme.context_menu_qss())
        duplicate = menu.addAction("复制节点")
        duplicate.triggered.connect(lambda: self._duplicate_node(node_id))
        toggle = menu.addAction("停用节点" if node["enabled"] else "启用节点")
        toggle.triggered.connect(lambda: self._toggle_node(node_id))
        menu.addSeparator()
        earlier = menu.addAction("向前移动")
        earlier.setEnabled(position > 0)
        earlier.triggered.connect(lambda: self._move_to(node_id, position - 1))
        later = menu.addAction("向后移动")
        later.setEnabled(position < len(self._nodes) - 1)
        later.triggered.connect(lambda: self._move_to(node_id, position + 1))
        menu.addSeparator()
        reset = menu.addAction("重置为默认参数")
        reset.triggered.connect(lambda: self._reset_node(node_id))
        remove = menu.addAction("移除节点")
        remove.triggered.connect(lambda: self._remove_node(node_id))
        menu.exec_(anchor.mapToGlobal(QPoint(0, anchor.height())))

    def open_parameter_dialog(self, node_id):
        node = self._node(node_id)
        if node is None:
            return None
        dialog = self._parameter_dialogs.get(node_id)
        if dialog is None:
            entry = self._entry_for_node(node)
            dialog = _ParameterDialog(
                node,
                self._position(node_id),
                self,
                entry=entry,
                revision=self._editor_revision,
                read_only=self._read_only_mode,
            )
            if self._read_only_mode:
                for control in dialog._controls.values():
                    control.setEnabled(False)
            dialog.edited.connect(self._on_parameter_edited)
            dialog.committed.connect(self._on_parameter_committed)
            self._parameter_dialogs[node_id] = dialog
            dialog.set_auto_status(self._execution_state, self._execution_message)
            self._position_dialog(dialog)
        dialog.show()
        dialog.raise_()
        dialog.activateWindow()
        return dialog

    def _position_dialog(self, dialog):
        card = self._node_cards.get(dialog.node_id)
        if card is None:
            return
        origin = card.mapToGlobal(QPoint(card.width() + 8, 0))
        screen = QApplication.screenAt(origin) or card.screen()
        available = screen.availableGeometry() if screen is not None else QRect(0, 0, 1920, 1080)
        available_height = max(dialog.minimumHeight(), available.height() - 16)
        if dialog.height() > available_height:
            dialog.resize(dialog.width(), available_height)
        offset = (len(self._parameter_dialogs) - 1) % 5 * 22
        x = origin.x() + offset
        if x + dialog.width() > available.right():
            x = card.mapToGlobal(QPoint(0, 0)).x() - dialog.width() - 8 - offset
        x = max(available.left() + 8, x)
        y = max(available.top() + 8, min(origin.y() + offset, available.bottom() - dialog.height() - 8))
        dialog.move(x, y)

    def _on_parameter_edited(self, node_id):
        if self._node(node_id) is None:
            return
        self._mark_pending()
        if not self._suspend_signals:
            self.pipeline_edited.emit()

    def _on_parameter_committed(self, node_id, params):
        sender = self.sender()
        if isinstance(sender, _ParameterDialog):
            if sender._stale or self._parameter_dialogs.get(node_id) is not sender:
                return
        node = self._node(node_id)
        if node is None:
            return
        node["params"] = deepcopy(params)
        card = self._node_cards.get(node_id)
        if card is not None:
            card.summary.setText(_parameter_summary(node, catalog=self._catalog))
        self._mark_pending()
        if not self._suspend_signals:
            self.pipeline_edited.emit()
            self.pipeline_committed.emit()

    def _sync_dialog(self, node):
        dialog = self._parameter_dialogs.get(node["id"])
        if dialog is not None:
            dialog.sync_node(node, self._position(node["id"]))

    def _sync_dialog_positions(self):
        for node_id, dialog in self._parameter_dialogs.items():
            position = self._position(node_id)
            if position >= 0:
                dialog.subtitle.setText(f"节点 {position + 1:02d} · {dialog._english_label}")

    def _close_all_dialogs(self):
        dialogs = list(self._parameter_dialogs.values())
        self._parameter_dialogs.clear()
        for dialog in dialogs:
            dialog._stale = True
            dialog._debounce.stop()
            dialog._dirty = False
            if dialog._custom_editor is not None:
                try:
                    dialog._custom_editor.dispose()
                except Exception:
                    pass
                dialog._custom_editor = None
            dialog.close()
            dialog.deleteLater()

    def closeEvent(self, event):
        self._disconnect_theme()
        self._close_all_dialogs()
        self.method_popup.close()
        super().closeEvent(event)
