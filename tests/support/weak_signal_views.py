"""D-01 的真实二维页面与窗口验收。调用方提供已启动的隔离内核和 QApplication。"""
from dataclasses import dataclass
from unittest import TestCase

import numpy as np
from PyQt5 import QtCore, QtTest, QtWidgets

from bandscope.contracts.services import CORE_DATA, CORE_SHELL, CORE_WORKSPACE, WorkspaceReceipt


_A = (
    (2, 1, 4, 0, 2, 1, 5, 0),
    (1, 5, 2, 1, 1, 3, 2, 2),
    (0, 2, 1, 0, 6, 2, 1, 1),
)
_B = ((8,) * 8,) * 3
_X = tuple(range(-4, 4))
_Y = (0, 1, 2)
_UNIT = "Å⁻¹"
_DEFAULT = "共 1 段\n-2 到 -1，共 2 列\n横轴单位 Å⁻¹"


@dataclass(frozen=True)
class WeakSignalViews:
    a: WorkspaceReceipt
    b: WorkspaceReceipt
    empty: WorkspaceReceipt


def make_views(kernel) -> WeakSignalViews:
    """以无源图保留两个同形异值的目标。空白视图切焦后，其他图仍在，能检出误用旧页。"""
    workspace = kernel.services.lookup(CORE_WORKSPACE)
    window = kernel.services.lookup(CORE_SHELL).ensure_window()
    window.resize(1280, 840)
    window.show()
    QtWidgets.QApplication.processEvents()

    def add_map(name, rows):
        # 通用二维页保存 (x, y)，页面快照按题面的 (y, x) 排列。
        return workspace.create_page(
            "builtin:generic_map2d", title=name, open_view=True, activate=False,
            params={"map": {
                "x": list(_X), "y": list(_Y), "data": np.asarray(rows).T.tolist(),
                "xlabel": "kx", "ylabel": "行", "x_unit": _UNIT, "y_unit": "", "value_label": "强度",
            }},
        )

    views = WeakSignalViews(add_map("图 A", _A), add_map("图 B", _B),
                            workspace.open_empty_view(activate=False))
    for target in (views.a, views.b, views.empty):
        if not target.ok or not target.view_opened or not target.view_id:
            raise AssertionError(f"未打开合成视图：{target}")
    if not views.a.page_id or not views.b.page_id or views.a.page_id == views.b.page_id or views.empty.page_id:
        raise AssertionError(f"需要两张独立图和空白视图：{views}")
    activate_a(kernel, views)
    return views


def _activate(kernel, target: WorkspaceReceipt) -> WorkspaceReceipt:
    workspace = kernel.services.lookup(CORE_WORKSPACE)
    receipt = workspace.activate_view(target.view_id)
    QtWidgets.QApplication.processEvents()
    active = workspace.active_view()
    if not receipt.ok or active is None or active.view_id != target.view_id:
        raise AssertionError(f"切换视图失败：{receipt}")
    if getattr(workspace.active_page(), "page_id", None) != target.page_id:
        raise AssertionError(f"目标页与活动页不一致：{target}")
    return receipt


def activate_a(kernel, views):
    return _activate(kernel, views.a)


def activate_b(kernel, views):
    return _activate(kernel, views.b)


def activate_empty(kernel, views):
    return _activate(kernel, views.empty)


def _check_inputs(case, kernel, views):
    workspace = kernel.services.lookup(CORE_WORKSPACE)
    data = kernel.services.lookup(CORE_DATA)
    for target, expected in ((views.a, _A), (views.b, _B)):
        page = workspace.get_page(target.page_id)
        case.assertIsNotNone(page)
        case.assertIsNone(page.source_id)
        original = page.provenance["params"]["map"]
        np.testing.assert_array_equal(original["data"], np.asarray(expected).T)
        np.testing.assert_array_equal(original["x"], _X)
        np.testing.assert_array_equal(original["y"], _Y)
        snapshot = data.capture_view_data(page_id=target.page_id, scope="displayed_current")
        case.assertEqual(snapshot.page_id, target.page_id)
        case.assertIsNone(snapshot.mask)
        case.assertEqual(tuple(snapshot.metadata["array_axis_order"]), (1, 0))
        np.testing.assert_array_equal(snapshot.array, expected)
        for axis, coords, unit in zip(snapshot.axes, (_X, _Y), (_UNIT, ""), strict=True):
            np.testing.assert_array_equal(axis.values, coords)
            case.assertEqual(axis.unit, unit)


def verify_views(case: TestCase, kernel, views: WeakSignalViews, revision: int) -> None:
    """通过真实插件入口和控件验收当前试用版，结束时回到图 A 和默认参数。"""
    case.assertIn(revision, (1, 2))
    activate_a(kernel, views)
    _check_inputs(case, kernel, views)
    shell = kernel.services.lookup(CORE_SHELL)

    def reveal():
        receipt = shell.execute_command("builtin.shell:open_plugin_panel", plugin_id="weak_signal")
        case.assertTrue(receipt.ok and receipt.result, receipt)
        QtWidgets.QApplication.processEvents()

    reveal()
    host = shell.slot_host("sidebar.right.cards")
    panels = host.widgets_for_item("weak_signal:card")
    case.assertEqual(len(panels), 1)
    panel = panels[0]
    case.assertTrue(panel.isVisible())
    threshold = panel.findChild(QtWidgets.QDoubleSpinBox, "weak_signal_threshold")
    length = panel.findChild(QtWidgets.QSpinBox, "weak_signal_length")
    scan = panel.findChild(QtWidgets.QAbstractButton, "weak_signal_scan")
    result = panel.findChild(QtWidgets.QLabel, "weak_signal_result")
    for widget in (threshold, scan, result):
        case.assertIsNotNone(widget)
    case.assertTrue(threshold.isVisible() and threshold.isEnabled())
    case.assertEqual(threshold.value(), 5)
    case.assertEqual(scan.text(), "检查弱信号")
    if revision == 1:
        case.assertIsNone(length)
    else:
        case.assertIsNotNone(length)
        case.assertTrue(length.isVisible() and length.isEnabled())
        case.assertEqual(length.value(), 2)

    def check(expected):
        # 换页后侧栏高度会变；如有必要，经同一入口重新滚动至插件面板。
        if not scan.visibleRegion().contains(scan.rect().center()):
            reveal()
        case.assertTrue(scan.isVisible() and scan.isEnabled())
        case.assertTrue(scan.visibleRegion().contains(scan.rect().center()), "检查按钮被遮挡")
        QtTest.QTest.mouseClick(scan, QtCore.Qt.LeftButton)
        QtWidgets.QApplication.processEvents()
        if result.visibleRegion().isEmpty():
            reveal()
        case.assertTrue(result.isVisible())
        case.assertFalse(result.visibleRegion().isEmpty(), "检查结果在可见区域外")
        case.assertEqual(result.text(), expected)

    check(_DEFAULT)
    threshold.setValue(6)
    case.assertEqual(result.text(), "")
    check("共 2 段\n-4 到 -1，共 4 列\n1 到 3，共 3 列\n横轴单位 Å⁻¹")
    activate_b(kernel, views)
    case.assertEqual(threshold.value(), 6)
    case.assertEqual(result.text(), "")
    check("共 0 段")
    activate_empty(kernel, views)
    case.assertEqual(result.text(), "")
    check("请先打开二维切片。")
    activate_a(kernel, views)
    case.assertEqual(result.text(), "")
    threshold.setValue(5)
    if revision == 2:
        length.setValue(1)
        case.assertEqual(length.value(), 1)
        check("共 4 段\n-4 到 -4，共 1 列\n-2 到 -1，共 2 列\n"
              "1 到 1，共 1 列\n3 到 3，共 1 列\n横轴单位 Å⁻¹")
        length.setValue(2)
        case.assertEqual(result.text(), "")
    check(_DEFAULT)
    _check_inputs(case, kernel, views)
