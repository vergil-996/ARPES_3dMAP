"""Free 3D scenes through the stock analysis toolchain and an isolated workspace."""
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from PyQt5.QtCore import QEvent
from PyQt5.QtWidgets import QApplication

from bandscope.builtin.agent.tools import chat_toolset
from bandscope.contracts.services import CORE_DATA, CORE_WORKSPACE
from bandscope.kernel.lifecycle import KernelRuntime
from tests.support.agent_science import pair


KIND = "builtin:generic_scene3d"


class AgentSceneTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.kernel = KernelRuntime(data_root=self.root / "kernel", load_external_plugins=False)
        self.addCleanup(self.app.sendPostedEvents, None, QEvent.DeferredDelete)
        self.addCleanup(self.app.processEvents)
        self.addCleanup(self.kernel.shutdown)
        boot = self.kernel.boot()
        self.assertTrue(boot.ok and boot.healthy, boot.to_dict())
        self.rt = self.kernel.active_instance("builtin.agent").plugin.runtime
        self.rt.set_authorization_level("auto")
        self.sid = self.rt.active_session().id
        self.assertEqual(self.rt.selected_sources(self.sid), [])
        self.ws = self.rt.workspace
        host = self.kernel.services.lookup(CORE_WORKSPACE)
        self.admission = self.enterContext(patch.object(host, "_view_admission", return_value=True))
        self.args = dict(page_kind=KIND, params={"scene": {"objects": [
            {"type": "box", "size": [1, 2, 3], "repeat": {"offset": [2, 0, 0], "count": 3}},
        ]}}, request_id="scene-1", open_view=True, activate=True)

    def call(self, name, *, session_id=None, **args):
        return self.rt.execute_tool(name, args, session_id=session_id or self.sid)

    def success(self, name, **args):
        result = self.call(name, **args)
        self.assertTrue(result.get("ok"), result)
        return result

    def test_analysis_guide_example_runs_in_empty_workspace(self):
        tools = chat_toolset("analysis", vision=False)
        self.assertIn(KIND, tools["create_result"].description)
        self.assertNotIn("observe_plot", tools)
        providers = self.success("list_page_types")["providers"]
        scene = next(p for p in providers if p["page_kind"] == KIND)
        self.assertFalse(scene["requires_source"])
        self.assertTrue(scene["declarative_scene_3d"])
        guide = self.success("inspect_plugin_contracts", topic="generic_scene3d")["text"]
        args, _ = json.JSONDecoder().raw_decode(guide[guide.index("{"):])
        tools["create_result"].validate(args)
        made = self.success("create_result", **args)
        self.assertTrue(made["page_registered"] and made["view_opened"] and made["focused"])
        self.assertEqual(len(self.ws.list_sources()), 0)
        pid = made["page_id"]
        self.assertEqual(self.ws.active_page().page_id, pid)
        info = self.success("describe_page", page_id=pid)
        self.assertEqual(info["scene_summary"]["types"], {"cylinder": 3, "mesh": 1})
        self.assertEqual(info["scene_summary"]["object_count"], 2)
        self.assertEqual(info["scene_summary"]["instance_count"], 4)
        self.assertFalse(info["snapshot"]["available"])
        self.assertNotIn("vertices", json.dumps(self.success("get_workspace")))
        self.assertEqual(self.call("measure", page_id=pid, operation="stats")["error_code"], "input_unavailable")

    def test_independent_geometry_does_not_read_or_grant_active_source(self):
        path = self.root / "other.npz"
        pair(3)[0].save(path, scan=None)
        loaded = self.kernel.services.lookup(CORE_DATA).load_source(str(path), activate=True, auto_open=False)
        self.assertTrue(loaded.ok, loaded)
        home = self.ws.create_page("builtin:home", source_id=loaded.source_id, open_view=True, activate=True)
        self.assertTrue(home.ok, home)
        # A foreign provider cannot exempt itself from the implicit-source check.
        display = self.kernel.services.lookup("builtin.display_controls.state")
        with patch.object(display, "owns_scene_provider", return_value=False):
            blocked = self.call("create_result", **dict(self.args, request_id="untrusted"))
            self.assertEqual(blocked.get("reason"), "implicit_target_not_granted", blocked)
        for key, target in (("parent_page_id", home.page_id), ("source_id", loaded.source_id),
                            ("page_id", home.page_id), ("target_view_id", home.view_id)):
            with self.subTest(key=key):
                failed = self.call("create_result", **dict(self.args, request_id=key, **{key: target}))
                self.assertEqual(failed.get("error_code"), "not_authorized", failed)
        independent = self.success("create_result", **self.args)
        pid = independent["page_id"]
        scene = self.ws.get_page(pid)
        self.assertIsNone(scene.parent_page_id)
        self.assertIsNone(scene.source_id)
        self.assertEqual(self.rt.selected_sources(self.sid), [])
        self.assertEqual([p["page_id"] for p in self.success("get_workspace")["pages"]], [pid])
        self.assertEqual(len(self.ws.list_pages()), 2)

    def test_invalid_scene_and_partial_registration_then_open_with_session_boundary(self):
        invalid = dict(self.args, params={"scene": {"objects": [{"type": "file"}]}}, request_id="bad")
        self.assertEqual(self.call("create_result", **invalid)["error_code"], "invalid_params")
        self.assertEqual(len(self.ws.list_pages()), 0)
        self.admission.return_value = False
        receipt = self.call("create_result", **self.args)
        self.assertTrue(receipt["page_registered"], receipt)
        self.assertFalse(receipt["view_opened"])
        pid = receipt["page_id"]
        self.assertEqual(self.success("describe_page", page_id=pid)["scene_summary"]["instance_count"], 3)
        self.admission.return_value = True
        self.success("manage_view", action="open", page_id=pid, request_id="open")
        other = self.rt.create_session(activate=False)
        self.rt.selected_sources(other.id)
        self.assertEqual(self.success("get_workspace", session_id=other.id)["pages"], [])
        for name, args in (("describe_page", {}), ("manage_view", {"action": "open", "request_id": "other"})):
            denied = self.call(name, page_id=pid, session_id=other.id, **args)
            self.assertEqual(denied.get("error_code"), "not_authorized", denied)
        self.assertTrue(self.rt.set_session_target(other.id, "", pid)["ok"])
        self.success("describe_page", page_id=pid, session_id=other.id)
        self.rt.release_recipient_access(self.sid)
        self.assertEqual(self.call("describe_page", page_id=pid)["error_code"], "not_authorized")

    def test_preview_is_whole_scene_only_and_image_has_owner(self):
        pid = self.success("create_result", **self.args)["page_id"]
        revision = self.success("describe_page", page_id=pid)["revision"]
        with patch("bandscope.rendering.scene3d.scene_png", return_value=b"scene png") as render:
            stale = self.call("observe_plot", page_id=pid, revision=revision + "-old")
            self.assertEqual(stale["error_code"], "stale_target")
            invalid = self.call("observe_plot", page_id=pid, revision=revision, plane="xy")
            self.assertEqual(invalid["error_code"], "invalid_arguments")
            render.assert_not_called()
            image = self.success("observe_plot", page_id=pid, revision=revision)
            render.assert_called_once()
        self.assertIsNone(self.rt.take_image(image["image_id"], session_id="other"))
        self.assertEqual(self.rt.take_image(image["image_id"], session_id=self.sid), b"scene png")

    def test_scene_control_validates_before_replacing_geometry_and_duplicate_is_readable(self):
        pid = self.success("create_result", **self.args)["page_id"]
        controls = self.success("inspect_controls", page_id=pid)["controls"]
        self.assertIn("param:scene", [item["id"] for item in controls])
        old = self.success("describe_page", page_id=pid)
        for index, control in enumerate(("param:scene", "param:scene.objects")):
            denied = self.call("operate_control", page_id=pid, control_id=control,
                               value='{"objects":[{"type":"sphere","radius":-1}]}', request_id=f"bad-{index}")
            self.assertEqual(denied.get("error_code"), "invalid_arguments", denied)
        self.assertEqual(self.success("describe_page", page_id=pid)["revision"], old["revision"])
        self.success("operate_control", page_id=pid, control_id="param:scene", request_id="change",
                     value='{"objects":[{"type":"sphere","radius":2}]}')
        self.assertEqual(self.success("describe_page", page_id=pid)["scene_summary"]["types"], {"sphere": 1})
        copied = self.success("manage_view", action="duplicate", page_id=pid, request_id="duplicate",
                              open_view=False, activate=False)
        self.assertNotEqual(copied["page_id"], pid)
        self.assertEqual(self.success("describe_page", page_id=copied["page_id"])["scene_summary"]["types"],
                         {"sphere": 1})
