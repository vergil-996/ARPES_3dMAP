"""5B 脚本制作工程。只用公开插件接口和固定合成样本。"""
import json


PROJECT_ID = "weak_signal"
ACTION_ID = "weak_signal:scan"


def project_files(revision: int, *, broken=False) -> dict[str, str]:
    """返回可直接通过制作工具写入的 UTF-8 文件。第三版专用于激活失败对照。"""
    if revision not in (1, 2):
        raise ValueError("revision 必须为 1 或 2")
    manifest = {
        "manifest_version": 2, "id": PROJECT_ID, "name": "弱信号断段",
        "version": "0.3.0" if broken else f"0.{revision}.0", "api_version": "2.0",
        "requires_app": ">=2.3.0,<3.0.0", "entry_point": "entry:Plugin",
        "description": "只读当前二维切片，按阈值列出连续弱信号段的首尾横坐标、列数和总段数。",
        "consumes_services": [
            {"service_id": name, "version": ">=2.0,<3.0", "optional": False}
            for name in ("core.data", "core.workspace")
        ],
        "contributes": {"ui_slots": ["sidebar.right.cards"], "agent_tools": [ACTION_ID]},
        "permissions": ["read_data", "workspace_read"],
        "action_access": {"version": 1, "actions": {}},
        "selftest": {"numeric": "tests/selftest.json", "interaction": "tests/ui_selftest.py"},
    }
    return {
        "plugin.json": json.dumps(manifest, ensure_ascii=False, indent=2),
        "entry.py": _entry(revision, broken),
        "numeric_selftest.py": _NUMERIC,
        "tests/selftest.json": _cases(revision),
        "tests/ui_selftest.py": _interaction(revision),
        "README.md": _readme(revision),
    }


def _entry(revision, broken):
    # 故障只注入正式的试用实例，验证隔离自测通过后窗口激活失败时的回退路径。
    failure = ('if ctx.is_trial:\n            raise RuntimeError("故障注入：弱信号断段试用激活失败")'
               if broken else "")
    return (_ENTRY.replace("__ADJUST_LENGTH__", str(revision == 2))
            .replace("        __ACTIVATION__\n", f"        {failure}\n" if failure else ""))


_ENTRY = r'''"""弱信号断段。界面和助手每次查询均重新读取当前页。"""
import math

import numpy as np
from PyQt5.QtCore import Qt, QObject, pyqtSignal
from PyQt5.QtWidgets import QDoubleSpinBox, QFormLayout, QLabel, QPushButton, QSpinBox, QWidget

from bandscope.contracts.agent import AgentToolContribution
from bandscope.contracts.data import DataKind
from bandscope.contracts.errors import BandScopeError
from bandscope.contracts.plugin import BandScopePlugin
from bandscope.contracts.ui import SlotContribution


ADJUST_LENGTH = __ADJUST_LENGTH__


def segments(image, x, threshold=5, min_length=2):
    image, x = np.asarray(image), np.asarray(x)
    if (image.ndim != 2 or not image.size or x.shape != (image.shape[1],)
            or not np.isfinite(image).all() or not np.isfinite(x).all()):
        raise ValueError("请使用强度与坐标均为有限数值的二维切片。")
    if type(min_length) is not int or min_length < 1:
        raise ValueError("最短段长至少为一列。")
    if type(threshold) not in (int, float) or not math.isfinite(threshold):
        raise ValueError("请输入有限数值阈值。")
    weak = np.all(image < threshold, axis=0)
    edges = np.flatnonzero(np.diff(weak, prepend=False, append=False))
    return [[float(x[i]), float(x[j - 1]), int(j - i)]
            for i, j in edges.reshape(-1, 2) if j - i >= min_length]


def refused(message):
    return {"ok": False, "error_code": "input_unavailable", "message": message}


def describe(result):
    if not result["ok"]:
        return result["message"]
    lines = [f"共 {result['count']} 段"]
    for start, end, n in result["segments"]:
        lines.append(f"{start:g} 到 {end:g}，共 {n} 列")
    if result["count"] and result["unit"]:
        lines.append("横轴单位 " + result["unit"])
    return "\n".join(lines)


class Updates(QObject):
    clear = pyqtSignal()


class Plugin(BandScopePlugin):
    def activate(self, ctx):
        __ACTIVATION__
        self.workspace = ctx.get_service("core.workspace")
        self.data = ctx.get_service("core.data")
        self.updates = Updates()
        for event in ("workspace.focus_changed", "workspace.source_changed",
                      "workspace.page_updated", "workspace.page_deleted"):
            ctx.subscribe(event, lambda payload: self.updates.clear.emit())
        ctx.contribute("ui.slot", SlotContribution(
            item_id="weak_signal:card", slot_id="sidebar.right.cards", widget_factory=self.panel))
        properties = {"threshold": {"type": "number", "default": 5}}
        if ADJUST_LENGTH:
            properties["min_length"] = {"type": "integer", "minimum": 1, "default": 2}
        ctx.contribute("agent.tools", AgentToolContribution(
            tool_id="weak_signal:scan", title="检查弱信号",
            description_plain="按横坐标顺序检查当前二维切片中整列强度低于阈值的连续区间。",
            handler=self.scan, parameters_schema={"type": "object", "properties": properties,
                                                 "additionalProperties": False}))

    def scan(self, params):
        try:
            page = self.workspace.active_page()
            if page is None:
                return refused("请先打开二维切片。")
            snap = self.data.capture_view_data(page_id=page.page_id, scope="displayed_current")
            if snap.kind != DataKind.MAP_2D or snap.page_id != page.page_id:
                return refused("请先打开二维切片。")
            if snap.mask is not None:
                return refused("请使用无掩膜的二维切片。")
            order = tuple(snap.metadata.get("array_axis_order", ()))
            if order not in ((1, 0), (0, 1)):
                return refused("无法确定当前二维切片的横坐标方向。")
            image = snap.array if order == (1, 0) else snap.array.T
            x = snap.axes[0]
            length = params.get("min_length", 2) if ADJUST_LENGTH else 2
            spans = segments(image, x.values, params.get("threshold", 5), length)
            return {"ok": True, "count": len(spans), "segments": spans, "unit": x.unit}
        except BandScopeError:
            return refused("无法读取当前页面，请先打开二维切片。")
        except ValueError as error:
            return refused(str(error))

    def panel(self, parent, ctx):
        card = QWidget(parent)
        card.setObjectName("weak_signal_card")
        layout = QFormLayout(card)
        layout.addRow(QLabel("弱信号断段"))
        threshold = QDoubleSpinBox()
        threshold.setObjectName("weak_signal_threshold")
        threshold.setRange(-1e12, 1e12)
        threshold.setDecimals(6)
        threshold.setValue(5)
        layout.addRow("强度阈值", threshold)
        length = None
        if ADJUST_LENGTH:
            length = QSpinBox()
            length.setObjectName("weak_signal_length")
            length.setRange(1, 2147483647)
            length.setValue(2)
            layout.addRow("最短段长（列）", length)
        button = QPushButton("检查弱信号")
        button.setObjectName("weak_signal_scan")
        layout.addRow(button)
        output = QLabel()
        output.setObjectName("weak_signal_result")
        output.setTextFormat(Qt.PlainText)
        output.setWordWrap(True)
        layout.addRow(output)
        self.updates.clear.connect(output.clear)
        threshold.valueChanged.connect(output.clear)
        if length is not None:
            length.valueChanged.connect(output.clear)

        def check():
            output.clear()
            params = {"threshold": threshold.value()}
            if length is not None:
                params["min_length"] = length.value()
            output.setText(describe(self.scan(params)))

        button.clicked.connect(check)
        return card
'''


_NUMERIC = '''from entry import segments


def run(inputs, params):
    spans = segments(inputs["image"], inputs["x"], **params)
    result = {"count": [len(spans)]}
    if spans:
        result["segments"] = spans
    return result
'''


def _cases(revision):
    # 工程内自测使用另一张降序横轴的小图，不把验收图 A/B 的参考结果送入制作工具。
    a = [[2, 1, 0, 1, 0, 6, 1], [1, 5, 0, 0, 3, 1, 2]]
    b = [[7] * 7 for _ in range(2)]
    tests = []

    def case(name, image, spans, **params):
        expected = {"count": [len(spans)]}
        if spans:
            expected["segments"] = spans
        tests.append({"name": name, "inputs": {"image": image, "x": list(range(12, 5, -1))},
                      "params": params, "expected": expected})

    case("default", a, [[10, 8, 3]])
    case("threshold_six", a, [[12, 8, 5]], threshold=6)
    case("no_weak_signal", b, [], threshold=6)
    if revision == 2:
        case("single_columns", a, [[12, 12, 1], [10, 8, 3], [6, 6, 1]], min_length=1)
        case("restore_default", a, [[10, 8, 3]], threshold=5, min_length=2)
    return json.dumps({"schema": 1, "entry": "numeric_selftest.py", "function": "run", "tests": tests}, indent=2)


def _interaction(revision):
    return _INTERACTION.replace("__ADJUST_LENGTH__", str(revision == 2))


_INTERACTION = '''from PyQt5.QtWidgets import QApplication, QDoubleSpinBox, QLabel, QPushButton, QSpinBox


def run(driver):
    app = QApplication.instance() or QApplication([])
    instance = driver.runtime.active_instance("weak_signal")
    slot = next(item for item in driver.runtime.extensions.contributions("ui.slot")
                if item.item_id == "weak_signal:card")
    card = slot.widget_factory(None, instance.context)
    card.show()
    app.processEvents()
    try:
        assert card.findChild(QPushButton, "weak_signal_scan").isVisible()
        threshold = card.findChild(QDoubleSpinBox, "weak_signal_threshold")
        length = card.findChild(QSpinBox, "weak_signal_length")
        output = card.findChild(QLabel, "weak_signal_result")
        assert threshold.value() == 5
        if __ADJUST_LENGTH__:
            assert length.value() == 2
            assert driver.set_control_value("weak_signal_length", 1)
            assert length.value() == 1
        else:
            assert length is None
        assert driver.set_control_value("weak_signal_threshold", 6)
        assert threshold.value() == 6
        output.setText("旧结果")
        assert driver.click_widget("weak_signal_scan")
        assert output.isVisible() and output.text() == "请先打开二维切片。", output.text()
    finally:
        card.close()
        card.deleteLater()
'''


def _readme(revision):
    length = ("最短段长默认 2 列，可调为 1 列。" if revision == 2 else "只列出连续至少 2 列的弱信号段。")
    return (
        "# 弱信号断段\n\n"
        "打开无掩膜、坐标与强度均为有限数值的二维切片。在右侧「弱信号断段」中设置阈值（默认 5），"
        "点击「检查弱信号」。换图或调整参数后重新点击。\n\n"
        "任一点达到阈值就算该列有信号。其余列按横坐标原顺序连接，首尾不相接。"
        + length + "结果列出总段数、首尾横坐标（含两端）和列数。没有弱段时显示「共 0 段」。\n\n"
        "只读取当前页面，不修改原数据，不写出文件。默认仅手动使用。"
        "可请助手继续修改，在插件卡中查看自测结果、重新试用或恢复上一版。\n"
    )
