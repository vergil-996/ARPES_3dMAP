"""Exercise the same GUI-thread actions used by the assistant and MCP."""
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from PyQt5.QtCore import Qt
from PyQt5.QtWidgets import QApplication

from bandscope.app.agent_operations import AgentSession
from tests.support.view_recipe import control_window, synthetic_npz


class AgentControls(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.w = w = control_window()
        self.addCleanup(w.close)
        path = Path(tmp.name) / "secret.npz"
        synthetic_npz(path)
        self.assertTrue(w.load_data(str(path)))
        w.core.source_identity.future.result(timeout=20)
        w.setAttribute(Qt.WA_DontShowOnScreen)
        w.show()
        self.app.processEvents()
        # The test plotter has no VTK box widgets.
        w._rebuild_interactive_box = Mock()
        self.ws = w.left_workspace
        self.home = self.ws.current_page_id
        self.sid = w.source_manager.active_id
        self.session = AgentSession(w, [self.sid], mode="auto")
        self.n = 0

    def call(self, tool, pid=None, error=None, **args):
        self.n += 1
        if tool != "get_workspace":
            args.update(source_id=self.sid, page_id=pid or self.ws.current_page_id)
        if tool in ("manage_view", "operate_control", "create_result"):
            args.setdefault("request_id", str(self.n))
        result = self.session.call(tool, args)
        self.assertEqual(result.get("error_code"), error, (args, result))
        self.assertNotIn("secret", json.dumps(result, allow_nan=False))
        return result

    def set_control(self, key, value, **kwargs):
        return self.call("operate_control", control_id=key,
                         value=value if isinstance(value, str) else json.dumps(value), **kwargs)

    def view(self, action, **args):
        return self.call("manage_view", action=action, **args)

    def test_duplicate_replay_and_grid(self):
        self.set_control("gamma", 55)
        duplicate = self.view("new", request_id="create")
        self.assertEqual(self.view("new", pid=self.home, request_id="create"), duplicate)
        self.assertEqual(duplicate["view_count"], 2)
        pid = duplicate["page_id"]
        self.assertNotEqual(self.home, pid)
        self.set_control("gamma", 72)
        self.set_control("gamma", 11, pid=self.home, error="stale_target")
        self.view("swap", other_page_id=self.home)
        self.assertEqual(self.ws.view_order[0], duplicate["view_id"])
        self.assertTrue(self.view("zoom")["zoomed"])
        self.assertFalse(self.view("unzoom")["zoomed"])
        self.assertEqual(self.view("close")["view_count"], 1)
        self.assertEqual(self.w.page_render.s_gamma.value(), 55)
        self.assertEqual(self.view("open", pid=pid)["view_count"], 2)
        self.assertEqual(self.view("open", pid=pid)["view_count"], 2)
        self.assertEqual(self.w.page_render.s_gamma.value(), 72)
        self.view("rename", title="view copy")
        self.assertEqual(self.ws.current_spec().title, "view copy")
        self.view("delete_page", error="declined")
        self.session.confirm = lambda *_: True
        self.view("delete_page")
        self.assertIsNone(self.ws.page_by_id(pid))
        self.view("delete_page", error="protected_page")

    def test_limit_no_orphan_page(self):
        for _ in range(5):
            self.view("new", pid=self.home)
        before = self.call("get_workspace")
        self.view("new", error="view_limit")
        self.call("create_result", action="slice_xy", error="view_limit")
        self.assertEqual(before, self.call("get_workspace"))

    def test_reopen_last_closed_view_and_shutdown_parked_canvas(self):
        self.assertEqual(self.view("close")["view_count"], 0)
        self.call("inspect_controls", error="stale_target")
        self.assertEqual(self.view("open")["view_count"], 1)
        self.view("new")
        parked = self.w.plotter
        self.view("close")
        current = self.w.plotter
        self.assertIsNot(parked, current)
        with patch.object(parked, "close") as close_parked, patch.object(current, "close") as close_current:
            self.doCleanups()
            close_parked.assert_called_once()
            close_current.assert_called_once()

    def test_source_picker_and_credential_prompts_are_excluded(self):
        from PyQt5.QtWidgets import QMessageBox, QPushButton
        picker = self.w.source_switcher_bar
        picker.show()
        hidden = QPushButton("secret", picker)
        hidden.show()
        self.call("inspect_controls", section="widgets")
        dialog = QMessageBox(self.w)
        with patch.object(QApplication, "activeModalWidget", return_value=dialog):
            self.assertFalse(self.call("inspect_controls", section="widgets")["controls"])
            self.assertFalse(self.call("inspect_controls", section="canvas")["controls"])

    def test_selection_clone_and_analysis(self):
        for i in (1, 2):
            result = self.set_control("selection", dict(bounds=[-1, 0, -2, 1, -1, 1], name="secret"))
            self.assertEqual(result["value"][-1]["id"], i)
        self.set_control("remove_selection", 1)
        self.view("new")
        self.assertEqual(self.call("describe_page")["selection_ids"], ["2"])
        self.set_control("selection", dict(id=2, bounds=[0, 1, 0, 2, -1, 1]))
        self.assertEqual(self.w.selection_controller.page_selections.entry(self.home, 2).selection.bounds[0], -1)
        self.set_control("box_mode", "none")
        self.call("create_result", action="slice_xz")
        value = self.set_control("axis_interval", [-1, 1])["value"]
        self.assertEqual((value["low"], value["up"]), (-1, 1))
        self.call("create_result", action="slice_xy", error="unsupported_page_kind")
        self.view("activate", pid=self.home)
        self.call("create_result", action="second_derivative", axis="X")
        self.assertEqual(self.ws.current_spec().params["derivative_axis"], 0)
        self.view("activate", pid=self.home)
        self.call("create_result", action="energy_dos")
        self.assertEqual(self.ws.current_spec().page_kind, "energy_dos")

    def test_controls_validate_and_apply(self):
        for key, value in [("gamma", 109), ("camera", {"other": 1}), ("opacity", [[0, 0], [1, 2]]),
                           ("time_interval", [1, -1]), ("colormap", "unknown"), ("rotation", "NaN"),
                           ("denoise", [{"label": "中值滤波", "params": {"size_e": 2}}]),
                           ("selection", {"bounds": [1, 2]})]:
            self.set_control(key, value, error="invalid_value")
        self.assertEqual(self.set_control("time_interval", [-1, 1])["value"]["up"], 1)
        self.assertEqual(self.set_control("camera", {"azimuth": 70})["value"]["azimuth"], 70)
        for key, value in [("opacity", [[0, 0], [1, 1]]), ("opacity_interpolation", "linear"),
                           ("gamma", 66), ("colormap", "inferno"), ("rotation", 10)]:
            self.assertEqual(self.set_control(key, value)["value"], value)
        self.assertIn("高斯平滑", self.call("inspect_controls", section="denoise")["controls"]["denoise"]["methods"])
        self.assertEqual(self.set_control("denoise", [{"label": "高斯平滑"}])["value"][0]["label"], "高斯平滑")
        self.assertEqual(self.set_control("denoise", [])["value"], [])

    def test_live_widget_scope_and_dispatch(self):
        with patch("bandscope.ui.agent_dialog.ProfileStore", autospec=True) as store:
            store.return_value.load.return_value = None
            self.w.open_agent()
        self.w.agent_dialog.key.setText("secret")
        items = self.call("inspect_controls", section="widgets")["controls"]
        self.assertNotIn("AI 助手", str(items))
        self.set_control("widget.unknown", "click", error="unknown_control")
        load = next(k for k, d in items.items() if d.get("label") == "打开数据")
        self.set_control(load, "click", error="declined")
        axes = next(k for k, d in items.items() if d.get("field") == "switch_axes")
        before = self.w.canvas_tool_overlay.switch_axes.isChecked()
        self.set_control(axes, "click")
        self.app.processEvents()
        self.assertNotEqual(before, self.w.canvas_tool_overlay.switch_axes.isChecked())

        self.assertIn("canvas.plot", self.call("inspect_controls", section="canvas")["controls"])
        self.set_control("canvas.plot", dict(points=[[0, 3]]), error="invalid_value")
        self.set_control("canvas.plot", dict(points=[[.5, .5]], wheel=1))
        self.set_control(axes, "click")
        self.session.revoke()
        self.app.processEvents()
        self.assertNotEqual(before, self.w.canvas_tool_overlay.switch_axes.isChecked())

    def test_regions_path_slice_and_source_switch(self):
        self.assertEqual(self.set_control("drawing_ratio", {"x": 1.2, "y": 1.2})["value"]["y"], 1.2)
        rid = self.set_control("enhancement", "add")["value"]["selected"]
        self.assertTrue(rid)
        self.set_control("enhancement", {"delete": rid})
        self.call("create_result", action="slice_xy")
        self.set_control("path_slice", [[0, 0], [0, 0]], error="invalid_value")
        self.set_control("path_slice", [[-.5, 0], [.5, 0]])
        self.assertEqual(self.ws.current_spec().page_kind, "path_slice")
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "another.npz"
            synthetic_npz(path, seed=5)
            self.assertTrue(self.w.load_data(str(path)))
            self.w.core.source_identity.future.result(timeout=20)
            other = self.w.source_manager.active_id
            self.assertNotEqual(self.sid, other)
            self.view("new", pid=self.home, error="inactive_source")
            self.view("switch_source", pid=self.home)
            self.assertEqual(self.w.source_manager.active_id, self.sid)
            self.assertEqual(self.ws.current_page_id, self.home)

    def test_registered_plugin_action_requires_confirm_and_revalidation(self):
        w = self.w
        w._integration_actions_for_parent = Mock(return_value=[("test:run", "Plugin", 1)])
        w._on_page_create_requested = Mock()
        key = "widget.plugin.test:run"
        self.assertIn(key, self.call("inspect_controls", section="widgets")["controls"])
        self.set_control(key, "click", error="declined")
        self.session.confirm = lambda *_: True
        self.set_control(key, "click")
        w._integration_actions_for_parent.return_value = []
        self.app.processEvents()
        w._on_page_create_requested.assert_not_called()
        w._integration_actions_for_parent.return_value = [("test:run", "Plugin", 1)]
        self.set_control(key, "click")
        self.app.processEvents()
        w._on_page_create_requested.assert_called_once_with(self.home, "test:run")
