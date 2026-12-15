# -*- coding: utf-8 -*-
"""Agent 浮标：四态判定、最小化折叠、单击展开、右键隐藏、位置读写与显隐范围。"""
import math
import os
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PyQt5.QtCore import QEvent, QPoint, QPointF, Qt
from PyQt5.QtGui import QMouseEvent
from PyQt5.QtWidgets import QApplication, QDialog, QMenu, QMessageBox, QPushButton, QWidget

from bandscope.agent.credentials import Provider, ProviderStore
from bandscope.agent.deepseek import ENDPOINT, MODEL
from bandscope.agent.sessions import SessionStore
from bandscope.agent.skills import SkillStore
from bandscope.ui import theme
from bandscope.ui.agent_config import AgentConfig
from bandscope.ui.agent_dialog import AgentDialog
from bandscope.ui.agent_pet import IDLE, UNREAD, WAITING, WORKING, AgentPet, AgentStateMark, attach_state_mark
from tests.support.agent import MemoryStore
from tests.ui.test_agent_dialog_binding import FakeController

QUESTION_CARD = {
    "kind": "question", "id": "pet-question", "status": "open",
    "questions": [{"id": "q", "prompt": "继续吗？", "context": "", "selection": "single",
                   "options": [{"id": "a", "label": "继续", "reason": "", "recommended": True},
                               {"id": "b", "label": "暂停", "reason": "", "recommended": False}],
                   "allow_text": False, "unit": ""}],
}


class _NoSources:
    """没有打开任何数据源：Agent 窗口只需要可迭代的列表与活动标识。"""

    active_id = None

    def __iter__(self):
        return iter(())


class _Settings:
    """QSettings 的内存替身：浮标位置只读写这一个键。"""

    def __init__(self):
        self.store = {}

    def value(self, key, default=None):
        return self.store.get(key, default)

    def setValue(self, key, value):
        self.store[key] = value


class _Toasts:
    def __init__(self):
        self.shown = []

    def show(self, text, level="info", title=None, duration_ms=None):
        self.shown.append((text, level, title))


class _Host(QWidget):
    """Agent 窗口的宿主替身：配置、数据源列表、设置、提示与打开入口。"""

    def __init__(self, config, settings):
        super().__init__()
        self.agent_config = config
        self.source_manager = _NoSources()
        self.settings = settings
        self.toast_manager = _Toasts()
        self.opened = 0
        self.agent_dialog = None

    def open_agent(self):
        self.opened += 1
        dialog = self.agent_dialog
        dialog.refresh_sources()
        dialog.showNormal()
        dialog.raise_()
        dialog.activateWindow()


def _dialog(case):
    """一个隔离的 Agent 窗口：内存凭据、临时会话目录、离屏宿主与替身控制器。"""
    tmp = tempfile.TemporaryDirectory()
    case.addCleanup(tmp.cleanup)
    store = MemoryStore()
    provider = Provider(ProviderStore.new_id(), "DeepSeek", ENDPOINT, MODEL, "test-only")
    store.save(provider)
    skill_store = SkillStore(Path(tmp.name) / "skills")
    config = AgentConfig(store=store, sessions=SessionStore(Path(tmp.name) / "sessions"),
                         skill_store=skill_store)
    host = _Host(config, _Settings())
    host.resize(1200, 800)
    host.show()
    case.addCleanup(host.close)
    models = patch("bandscope.ui.agent_dialog.list_models", lambda key, endpoint, timeout=30: [MODEL])
    models.start()
    case.addCleanup(models.stop)
    controller = FakeController(host, config)
    panel = AgentDialog(host, controller=controller, skill_store=skill_store)
    controller.listener = panel._on_event
    host.agent_dialog = panel
    case.addCleanup(panel.close)
    QApplication.instance().processEvents()
    panel.pet._app_active = lambda: True  # 离屏环境里应用拿不到激活状态
    return panel, host, provider, controller


def _mouse(kind, widget, pos, button=Qt.LeftButton, buttons=Qt.LeftButton):
    return QMouseEvent(kind, QPointF(pos), QPointF(widget.mapToGlobal(pos)), button, buttons, Qt.NoModifier)


def _press(widget, pos):
    QApplication.sendEvent(widget, _mouse(QEvent.MouseButtonPress, widget, pos))


def _move(widget, pos):
    QApplication.sendEvent(widget, _mouse(QEvent.MouseMove, widget, pos))


def _release(widget, pos):
    QApplication.sendEvent(widget, _mouse(QEvent.MouseButtonRelease, widget, pos, buttons=Qt.NoButton))


def _right_click(widget, pos):
    QApplication.sendEvent(widget, _mouse(QEvent.MouseButtonPress, widget, pos,
                                          button=Qt.RightButton, buttons=Qt.RightButton))


def _enter(widget):
    QApplication.sendEvent(widget, QEvent(QEvent.Enter))


def _leave(widget):
    QApplication.sendEvent(widget, QEvent(QEvent.Leave))


def _settle(widget, limit=60):
    """把升降与放大的动画走到收敛：定时器停下才算结束。"""
    for _ in range(limit):
        if not widget._timer.isActive():
            return
        widget._tick()
    raise AssertionError("动画没有收敛")


def _converge(widget, limit=60):
    """把动画走到收敛，不管定时器是否因为呼吸继续跑。"""
    for _ in range(limit):
        if not widget._pending_motion():
            return
        widget._tick()
    raise AssertionError("动画没有收敛")


def _lens_pixel(pet):
    """灯珠透镜中心那一点的实际颜色（按抓图的实际像素尺寸换算）。"""
    image = pet.grab().toImage()
    return image.pixelColor(round(pet.CENTER_X * image.width() / pet.WIDTH),
                            round(pet.CENTER_Y * image.height() / pet.HEIGHT))


class _DialogCase(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        self.panel, self.host, self.provider, self.controller = _dialog(self)


class ActivityTests(_DialogCase):
    def test_states_come_from_controller_snapshot_and_pending_cards(self):
        panel, controller = self.panel, self.controller
        panel.show()
        self.app.processEvents()
        self.assertEqual(panel.activity(), (IDLE, "空闲"))
        controller.update(running=True, state="preparing", can_stop=True)
        self.assertEqual(panel.activity(), (WORKING, "正在准备任务"))
        controller.update(running=True, state="running")
        self.assertEqual(panel.activity(), (WORKING, "正在思考…"))
        controller.update(running=True, state="waiting_background")
        self.assertEqual(panel.activity(), (WORKING, "正在后台计算…"))
        controller.update(running=True, state="waiting_answer")
        self.assertEqual(panel.activity(), (WAITING, "正在等你回答"))
        controller.update(running=True, state="waiting_approval")
        self.assertEqual(panel.activity(), (WAITING, "正在等你确认"))
        controller.update(running=True, state="waiting_plan")
        self.assertEqual(panel.activity(), (WAITING, "正在等你确认计划"))
        controller.update(running=True, state="running")
        controller.push_card(QUESTION_CARD)
        self.assertEqual(panel.activity(), (WAITING, "正在等你回答"))
        controller.push_card(dict(QUESTION_CARD, status="answered"))
        controller.update(running=False, state="idle", can_stop=False)
        self.assertEqual(panel.activity(), (IDLE, "空闲"))
        panel._confirming, panel._awaiting_name = True, "export_1d"
        self.assertEqual(panel.activity(), (WAITING, "正在等你确认：export_1d"))
        panel._confirming, panel._awaiting_name = False, ""
        panel._mcp_seen = time.monotonic()
        self.assertEqual(panel.activity(), (WORKING, "外部 MCP 客户端正在操作"))
        panel._mcp_seen = 0.0
        panel._unread, panel._unread_text = True, "回复已完成，点开查看"
        self.assertEqual(panel.activity(), (UNREAD, "回复已完成，点开查看"))

    def test_finish_while_hidden_leaves_an_unread_mark_that_showing_clears(self):
        panel, controller = self.panel, self.controller
        panel._record({"kind": "assistant", "text": "已改好"})
        controller.update(running=True, state="running", can_stop=True)
        panel.hide()
        controller.update(running=False, state="done", can_stop=False)
        self.assertEqual(panel.activity(), (UNREAD, "任务已完成，点开查看"))
        self.assertEqual(panel.pet._state, UNREAD)
        self.assertIn("已完成", panel.pet.toolTip())
        panel.show()
        self.app.processEvents()
        self.assertEqual(panel.activity()[0], IDLE)

    def test_a_notice_ends_the_turn_as_an_unread_stop(self):
        panel, controller = self.panel, self.controller
        panel.hide()
        controller.update(running=True, state="running", can_stop=True)
        controller.push_notice("已停止 · 你已拒绝本次操作。")
        controller.update(running=False, state="stopped", can_stop=False)
        self.assertEqual(panel.activity(), (UNREAD, "已停止 · 你已拒绝本次操作。"))

    def test_finish_while_visible_leaves_no_mark(self):
        panel, controller = self.panel, self.controller
        panel.show()
        self.app.processEvents()
        controller.update(running=True, state="running", can_stop=True)
        controller.update(running=False, state="done", can_stop=False)
        self.assertEqual(panel.activity()[0], IDLE)

    def test_external_tool_call_reads_as_working_for_a_moment(self):
        panel = self.panel
        panel._report("describe_page", {"page_id": "p"},
                      {"ok": True, "kind": "3d", "selection_ids": []}, "mcp")
        self.assertEqual(panel.activity(), (WORKING, "外部 MCP 客户端正在操作"))
        panel._mcp_seen = time.monotonic() - 5
        self.assertEqual(panel.activity()[0], IDLE)


class SurfaceTests(_DialogCase):
    def test_minimize_folds_into_the_pet_and_keeps_the_task(self):
        panel, controller = self.panel, self.controller
        panel.show()
        self.app.processEvents()
        controller.update(running=True, state="running", can_stop=True)
        bridge = panel.bridge
        panel.config.set_temp_key(self.provider.id, "session-only")
        panel.showMinimized()
        self.app.processEvents()
        self.app.processEvents()
        self.assertFalse(panel.isVisible())
        self.assertFalse(panel.isMinimized())
        self.assertEqual(panel.surface, "pet")
        self.assertTrue(panel.pet.isVisible())
        self.assertTrue(controller.snapshot()["running"])
        self.assertIs(panel.bridge, bridge)
        self.assertEqual(panel.config.temp_keys.get(self.provider.id), "session-only")

    def test_closing_tears_down_the_pet_and_resets_the_surface(self):
        panel = self.panel
        panel.show()
        panel.collapse()
        panel._unread = True
        panel.config.set_temp_key(self.provider.id, "session-only")
        # 主窗口关闭时，对收起状态的 Agent 调用的就是 reject()。
        panel.reject()
        self.assertEqual(panel.surface, "window")
        self.assertFalse(panel.pet.isVisible())
        self.assertFalse(panel._unread)
        self.assertEqual(panel.config.temp_keys, {})
        # 「隐藏」不写盘：下次折叠时浮标重新出现。
        panel.show()
        panel.collapse()
        self.assertTrue(panel.pet.isVisible())

    def test_closing_the_visible_window_tears_down_too(self):
        panel = self.panel
        panel.show()
        panel.config.set_temp_key(self.provider.id, "session-only")
        panel.close()
        self.assertEqual(panel.surface, "window")
        self.assertFalse(panel.isVisible())
        self.assertEqual(panel.config.temp_keys, {})

    def test_pending_card_reads_as_waiting_while_collapsed(self):
        panel, controller = self.panel, self.controller
        panel.show()
        self.app.processEvents()
        panel.collapse()
        controller.push_card(QUESTION_CARD)
        seen = {"state": panel.activity()[0], "surface": panel.surface, "pet": panel.pet._state}
        self.assertEqual(seen, {"state": WAITING, "surface": "pet", "pet": WAITING})
        controller.push_card(dict(QUESTION_CARD, status="answered"))
        self.assertEqual(panel.activity()[0], IDLE)

    def test_reopening_scrolls_to_the_pending_card(self):
        panel, controller = self.panel, self.controller
        panel.show()
        self.app.processEvents()
        controller.push_card(QUESTION_CARD)
        panel.collapse()
        self.app.processEvents()
        with patch.object(panel.scroll, "ensureWidgetVisible") as ensure:
            panel.show()
            self.app.processEvents()
        ensure.assert_called_once()
        self.assertIs(ensure.call_args[0][0], panel._waiting_widget)

    def test_confirm_while_collapsed_returns_to_the_window_first(self):
        panel = self.panel
        panel.show()
        panel.collapse()
        seen = {}

        def answer(_dialog):
            seen["state"] = panel.activity()[0]
            seen["surface"] = panel.surface
            return QMessageBox.No

        with patch.object(QMessageBox, "exec_", answer):
            self.assertFalse(panel._confirm("允许本机客户端访问以下数据源？"))
        self.assertEqual(self.host.opened, 1)
        self.assertEqual(seen, {"state": WAITING, "surface": "window"})
        self.assertEqual(panel.activity()[0], IDLE)

    def test_waiting_while_hidden_notifies_once_per_entry(self):
        panel, controller = self.panel, self.controller
        panel.hide_pet()
        controller.update(running=True, state="waiting_approval", can_stop=True)
        panel._emit_activity()
        self.assertEqual(self.host.toast_manager.shown,
                         [("Agent 正在等你确认", "info", "Agent")])
        controller.update(state="running")
        panel._emit_activity()
        controller.update(state="waiting_answer")
        panel._emit_activity()
        self.assertEqual(len(self.host.toast_manager.shown), 2)
        self.assertEqual(self.host.toast_manager.shown[-1],
                         ("Agent 正在等你回答", "info", "Agent"))

    def test_waiting_with_the_pet_or_window_on_screen_does_not_notify(self):
        panel, controller = self.panel, self.controller
        panel.show()
        panel.collapse()
        controller.update(running=True, state="waiting_approval", can_stop=True)
        panel._surface = "window"
        panel._emit_activity()
        self.assertEqual(self.host.toast_manager.shown, [])


class PetInteractionTests(_DialogCase):
    def test_click_reopens_the_window_and_a_drag_only_moves(self):
        panel = self.panel
        panel.show()
        self.app.processEvents()
        self.host.settings.store["agent/pet_pos"] = "100,100"
        panel.collapse()
        self.app.processEvents()
        pet = panel.pet
        self.assertEqual(pet.pos(), QPoint(100, 100))
        _press(pet, QPoint(34, 34))
        _release(pet, QPoint(34, 34))
        self.assertEqual(self.host.opened, 1)
        self.assertTrue(panel.isVisible())
        self.assertFalse(pet.isVisible())
        self.assertEqual(panel.surface, "window")

        panel.collapse()
        self.app.processEvents()
        self.assertEqual(pet.pos(), QPoint(100, 100))
        _press(pet, QPoint(34, 34))
        _move(pet, QPoint(74, 64))
        _release(pet, QPoint(74, 64))
        self.assertEqual(self.host.opened, 1)
        self.assertEqual(pet.pos(), QPoint(140, 130))
        self.assertEqual(self.host.settings.store["agent/pet_pos"], "140,130")
        self.assertEqual(panel.surface, "pet")

    def test_right_click_menu_opens_or_hides(self):
        panel = self.panel
        panel.show()
        panel.collapse()
        self.app.processEvents()
        pet = panel.pet
        opened = []
        with patch.object(QMenu, "exec_", lambda self, *args: opened.append(self)):
            _right_click(pet, QPoint(34, 34))
        menu = opened[-1]
        self.assertEqual([action.text() for action in menu.actions()], ["打开 Agent 窗口", "隐藏浮标"])
        menu.actions()[1].trigger()
        self.assertEqual(panel.surface, "hidden")
        self.assertFalse(pet.isVisible())
        # 隐藏后顶部栏按钮仍能回到窗口。
        self.host.open_agent()
        self.assertEqual(panel.surface, "window")
        self.assertTrue(panel.isVisible())

        panel.collapse()
        with patch.object(QMenu, "exec_", lambda self, *args: opened.append(self)):
            _right_click(pet, QPoint(34, 34))
        opened[-1].actions()[0].trigger()
        self.assertEqual(self.host.opened, 2)
        self.assertEqual(panel.surface, "window")

    def test_saved_position_is_read_clamped_and_falls_back(self):
        panel = self.panel
        pet = panel.pet
        area = QApplication.primaryScreen().availableGeometry()
        self.host.settings.store["agent/pet_pos"] = "100,120"
        panel.collapse()
        self.assertEqual(pet.pos(), QPoint(100, 120))
        self.host.settings.store["agent/pet_pos"] = f"{area.right() + 500},{area.bottom() + 500}"
        pet._place()
        self.assertEqual(pet.pos(), QPoint(area.right() - pet.WIDTH + 1, area.bottom() - pet.HEIGHT + 1))
        self.host.settings.store["agent/pet_pos"] = "not-a-position"
        self.assertIsNone(pet._read_position())
        del self.host.settings.store["agent/pet_pos"]
        panel.hide_pet()
        panel.collapse()
        self.assertEqual(pet.pos(), pet._clamp(self.host.mapToGlobal(
            QPoint(self.host.width() - pet.WIDTH - 24, self.host.height() - pet.HEIGHT - 24))))

    def test_theme_change_repaints_the_pet(self):
        panel = self.panel
        panel.collapse()
        self.addCleanup(theme.set_theme, theme.current_theme())
        repaints = []
        panel.pet.update = lambda: repaints.append(1)
        theme.changed.emit("dark")
        self.assertEqual(len(repaints), 1)
        first = "dark" if theme.current_theme() == "light" else "light"
        theme.set_theme(first)
        theme.set_theme("light" if first == "dark" else "dark")
        self.assertGreaterEqual(len(repaints), 2)


class ScopeTests(_DialogCase):
    def test_pet_follows_host_visibility_and_app_activation(self):
        panel = self.panel
        panel.collapse()
        pet = panel.pet
        self.assertTrue(pet.isVisible())
        pet._app_active = lambda: False
        pet._sync_visibility()
        self.assertFalse(pet.isVisible())
        pet._app_active = lambda: True
        pet._sync_visibility()
        self.assertTrue(pet.isVisible())
        self.host.hide()
        self.assertFalse(pet.isVisible())
        self.host.show()
        self.assertTrue(pet.isVisible())
        self.host.showMinimized()
        self.app.processEvents()
        self.assertFalse(pet.isVisible())
        self.host.showNormal()
        self.app.processEvents()
        self.assertTrue(pet.isVisible())

    def test_pet_yields_while_another_dialog_is_in_front(self):
        panel = self.panel
        panel.collapse()
        pet = panel.pet
        self.assertTrue(pet.isVisible())
        other = QDialog(self.host)
        other.show()
        self.app.processEvents()
        pet._sync_visibility()
        self.assertFalse(pet.isVisible())
        other.close()
        self.app.processEvents()
        pet._sync_visibility()
        self.assertTrue(pet.isVisible())


class LampTests(_DialogCase):
    def _state(self, name):
        """把窗口摆成指定状态并让灯珠跟上。"""
        panel, controller = self.panel, self.controller
        panel._confirming = False
        panel._awaiting_name = ""
        panel._unread = False
        panel._mcp_seen = 0.0
        if name == WORKING:
            controller.update(running=True, state="running", can_stop=True)
        elif name == WAITING:
            controller.update(running=True, state="waiting_approval", can_stop=True)
        elif name == UNREAD:
            controller.update(running=False, state="idle", can_stop=False)
            panel._unread = True
        else:
            controller.update(running=False, state="idle", can_stop=False)
        panel._emit_activity()
        return panel.pet

    def test_lamp_colour_and_level_per_state(self):
        pet = self._state(IDLE)
        self.assertEqual(pet._state, IDLE)
        self.assertEqual(pet._level, 0.0)
        pet = self._state(WORKING)
        pet._phase = 0.0
        self.assertAlmostEqual(pet._level, 1.0)
        pet._phase = math.pi
        self.assertAlmostEqual(pet._level, 0.44)
        self.assertEqual(pet.lamp_color().name(), "#ffffff")
        pet = self._state(UNREAD)
        self.assertEqual(pet._level, 1.0)
        self.assertEqual(pet.lamp_color().name(), "#ffffff")
        pet = self._state(WAITING)
        self.assertNotEqual(pet.lamp_color().name(), "#ffffff")
        self.assertEqual(pet._scale_target, pet.WAIT_SCALE)

    def test_painted_lens_tells_idle_unread_and_waiting_apart(self):
        pet = self._state(IDLE)
        dark = _lens_pixel(pet)
        pet = self._state(UNREAD)
        white = _lens_pixel(pet)
        pet = self._state(WAITING)
        pet._phase = 0.0
        amber = _lens_pixel(pet)
        self.assertLess(dark.value(), 140)
        self.assertEqual((white.red(), white.green(), white.blue()), (255, 255, 255))
        self.assertGreater(amber.red() - amber.blue(), 40)


class ElevationTests(_DialogCase):
    def test_hover_lifts_press_sinks_and_leaving_settles(self):
        panel = self.panel
        panel.collapse()
        self.app.processEvents()
        pet = panel.pet
        centre = QPoint(pet.CENTER_X, pet.CENTER_Y)
        self.assertEqual(pet._elev, 0.0)
        _enter(pet)
        _settle(pet)
        self.assertEqual(pet._elev, 1.0)
        self.assertAlmostEqual(pet._lift(), -2.0)
        self.assertAlmostEqual(pet._tilt(), pet.RING_TILT_HOVER)
        self.assertEqual(pet._shadow(), pet._SHADOW_HOVER)
        self.assertFalse(pet._timer.isActive())  # 空闲时不呼吸，收敛后停表
        _press(pet, centre)
        _settle(pet)
        self.assertEqual(pet._elev, -0.5)
        self.assertAlmostEqual(pet._lift(), 0.5)
        self.assertEqual(pet._shadow(), pet._SHADOW_PRESS)
        _leave(pet)
        self.assertEqual(pet._elev_target, -0.5)  # 按着离开：保持按下
        _release(pet, centre)
        _settle(pet)
        self.assertEqual(pet._elev, 0.0)
        self.assertEqual(self.host.opened, 1)


class MaskTests(_DialogCase):
    def test_hit_area_is_the_figure_not_the_window(self):
        panel = self.panel
        panel.collapse()
        self.app.processEvents()
        pet = panel.pet
        self.assertEqual((pet.width(), pet.height()), (pet.WIDTH, pet.HEIGHT))
        mask = pet.mask()
        self.assertTrue(mask.contains(QPoint(pet.CENTER_X, pet.CENTER_Y)))
        self.assertTrue(mask.contains(QPoint(60, 30)))  # 环的右端
        self.assertTrue(mask.contains(QPoint(36, 61)))  # 投影
        self.assertFalse(mask.contains(QPoint(1, 1)))
        self.assertFalse(mask.contains(QPoint(pet.WIDTH - 1, 1)))
        self.assertFalse(mask.contains(QPoint(1, pet.HEIGHT - 1)))

    def test_waiting_enlarges_the_figure_and_keeps_the_corners_free(self):
        panel, controller = self.panel, self.controller
        panel.collapse()
        controller.update(running=True, state="waiting_approval", can_stop=True)
        panel._emit_activity()
        pet = panel.pet
        _converge(pet)
        self.assertAlmostEqual(pet._scale, pet.WAIT_SCALE)
        self.assertTrue(pet.mask().contains(QPoint(pet.CENTER_X, pet.CENTER_Y)))
        self.assertFalse(pet.mask().contains(QPoint(1, 1)))


class RingTests(_DialogCase):
    def test_used_span_runs_across_the_front_then_the_back(self):
        span = AgentPet._used_span
        self.assertEqual(span(0.25, True), (180.0, 270.0))
        self.assertLessEqual(span(0.25, False)[1], span(0.25, False)[0])
        self.assertEqual(span(0.75, True), (180.0, 360.0))
        self.assertEqual(span(0.75, False), (0.0, 90.0))
        self.assertEqual(span(1.0, False), (0.0, 180.0))
        self.assertEqual(span(0.0, True), (180.0, 180.0))

    def test_ring_share_follows_the_context_window(self):
        panel = self.panel
        panel.current.context_tokens = 420_000
        panel._emit_activity()
        self.assertAlmostEqual(panel.pet._share, 420_000 / panel.config.context_tokens)


class MarkTests(_DialogCase):
    def test_mark_shows_only_while_the_pet_is_hidden_and_busy(self):
        panel, controller = self.panel, self.controller
        button = QPushButton("Agent")
        button.setFixedSize(74, 32)
        self.addCleanup(button.deleteLater)
        button.show()
        mark = attach_state_mark(button, panel)
        self.assertIs(attach_state_mark(button, panel), mark)
        self.assertIsInstance(mark, AgentStateMark)
        self.assertFalse(mark.isVisible())
        panel.show()
        self.app.processEvents()
        panel.hide_pet()
        self.assertFalse(mark.isVisible())
        controller.update(running=True, state="running", can_stop=True)
        panel._emit_activity()
        self.assertTrue(mark.isVisible())
        self.assertEqual(mark._state, WORKING)
        panel._surface = "pet"
        panel._emit_activity()
        self.assertFalse(mark.isVisible())
        panel._surface = "hidden"
        controller.update(running=False, state="idle", can_stop=False)
        panel._emit_activity()
        self.assertFalse(mark.isVisible())


if __name__ == "__main__":
    unittest.main()
