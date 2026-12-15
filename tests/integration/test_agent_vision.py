import base64
from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
import subprocess
import tempfile
import time
import unittest
from unittest.mock import Mock, patch

import numpy as np
from PyQt5.QtCore import QTimer
from PyQt5.QtWidgets import QApplication, QLabel

from bandscope.agent.credentials import Provider, ProviderStore
from bandscope.agent.deepseek import ENDPOINT, MODEL, Turn
from bandscope.agent.tools import Rejected
from bandscope.app.agent_operations import AgentSession
from bandscope.rendering.agent_plot import Panel, render_plot
from bandscope.ui.agent_common import _Approval
from tests.support.agent import isolated_agent
from tests.support.agent_vision import plot_context, pocket_pair, write_pocket_source
from tests.support.view_recipe import control_window


class PlotMapping(unittest.TestCase):
    def test_swapping_pockets_preserves_global_profile_but_not_the_image(self):
        page = {"axes": {key: {"label": key} for key in ("X", "Y", "E")}}
        first, second = pocket_pair(5)
        np.testing.assert_allclose(first[0].sum(), second[0].sum())
        images = [render_plot(plot_context(image), page, {"indices": [0]}) for image, _ in (first, second)]
        self.assertEqual(images[0][2], images[1][2])
        self.assertNotEqual(images[0][0], images[1][0])

    def test_nonuniform_descending_cropped_and_flipped(self):
        coords = {"X": np.array([-9, 0, 1, 5, 9]), "E": np.array([10, 8, 6, 4])}
        panel = Panel(1, (2, 2), (1, 3), (0, 3), False)
        self.assertEqual(panel.locate(coords, [.5, 0]), ((3, 3), (3, 3)))
        flipped = Panel(1, (2, 2), (1, 3), (0, 3), True)
        self.assertEqual(flipped.locate(coords, [.5, 0]), ((3, 3), (0, 0)))
        self.assertEqual(panel.locate(coords, [0, 0, 1, 1]), ((1, 3), (0, 3)))

    def test_ambiguous_axes_rejected_before_pointing(self):
        panel = Panel(2, (0, 0), (0, 2), (0, 1), False)
        for values in ([0, 1, 1], [0, 3, 2], [0, np.nan, 2], [0, 1]):
            with self.subTest(values=values), self.assertRaisesRegex(Rejected, "invalid_plot_axis"):
                panel.locate({"X": values, "Y": [0, 1]}, [.2, .8])

    def test_masked_crop_uses_absolute_indices_and_skips_invalid_pixels(self):
        page = {"axes": {key: {"label": key} for key in ("X", "Y", "E")}}
        data = np.arange(24, dtype=float).reshape(3, 4, 2)
        mask = np.ones(data.shape, dtype=bool)
        mask[1, 1, 1] = False
        data[2, 3, 1] = np.nan
        context = dict(view="3d", data=data, valid_mask=mask, data_bounds=(3, 5, 2, 5, 4, 5),
                       coords={key: np.arange(8) for key in page["axes"]})
        _, panels, _ = render_plot(context, page, {"indices": [5]})
        _, _, result = render_plot(context, page, {"region": [0, 0, 1, 1]}, panels[0])
        region = result["region"]
        self.assertEqual(region["indices"], ((3, 5), (2, 5)))
        self.assertEqual(region["valid"], 10)
        self.assertEqual(region["total"], np.nansum(data[:, :, 1]) - data[1, 1, 1])


class AgentVision(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.window = control_window()
        self.addCleanup(self.window.close)
        path = self.root / "private-sample.npz"
        self.truth = write_pocket_source(path)
        self.assertTrue(self.window.load_data(str(path)))
        self.window.core.source_identity.future.result(timeout=20)
        self.source = self.window.source_manager.active_id
        self.approve = Mock(return_value=True)
        self.session = AgentSession(self.window, [self.source], approve_image=self.approve)
        self.workspace = self.window.left_workspace
        self.target = dict(source_id=self.source, page_id=self.workspace.current_page_id)
        self.page = self.session.call("describe_page", self.target)
        self.args = dict(self.target, revision=self.page["revision"])

    def observe(self, **options):
        result = self.session.call("observe_plot", dict(self.args, **options))
        self.assertTrue(result["ok"], result)
        self.assertNotIn("private-sample", json.dumps(result))
        return result

    def test_follow_up_maps_indices_and_never_creates_a_real_selection(self):
        initial = self.observe(indices=[1, 4, 7])
        self.assertEqual(len(initial["panels"]), 3)
        image_id = initial["image_id"]
        self.assertTrue(self.session.take_image(image_id).startswith(b"\x89PNG"))
        with self.assertRaisesRegex(Rejected, "revoked"):
            self.session.take_image(image_id)
        center = (np.argwhere(self.truth).mean(axis=0) + .5) / self.truth.shape
        result = self.observe(image_id=image_id, panel=2, region=[float(center[0]), 1-float(center[1])],
                              zoom=True)
        horizontal, vertical = result["region"]["indices"]
        self.assertTrue(self.truth[horizontal[0], vertical[0]])
        self.assertEqual(result["panels"][0]["indices"], (4, 4))
        zoomed = self.observe(image_id=result["image_id"], region=[0, 0, 1, 1])
        self.assertEqual(zoomed["region"]["indices"][0], result["panels"][0]["horizontal"])
        self.assertEqual(self.page, self.session.call("describe_page", self.target))
        self.assertEqual(self.workspace.current_page_id, self.target["page_id"])
        self.assertFalse(self.session.history)

    def test_plane_indices_scope_and_revision(self):
        initial = self.observe(plane="xz", indices=[17])
        sampled = self.observe(image_id=initial["image_id"], region=[0, 0, 1, 1])
        self.assertEqual(sampled["region"]["axes"], ("X", "E"))
        self.assertEqual(sampled["region"]["bounds"], [-1., 1., -1., 1.])
        self.assertEqual(sampled["region"]["valid"], 96 * 9)
        expected = self.window.core.raw_data[:, 17, :, 0].sum(dtype=np.float64)
        self.assertAlmostEqual(sampled["region"]["total"], expected)
        for extra, error in (({"indices": [9]}, "invalid_value"),
                             ({"source_id": "ungranted"}, "not_authorized"),
                             ({"image_id": "fake", "region": [.2, .3]}, "stale_target")):
            self.assertEqual(self.session.call("observe_plot", self.args | extra)["error_code"], error)
        self.approve.assert_not_called()
        self.session.update([], None, "always")
        with self.assertRaisesRegex(Rejected, "revoked"):
            self.session.take_image(initial["image_id"])

    def test_image_mode_changes_do_not_enable_unsupported_recipients_or_bypass_scope(self):
        unsupported = AgentSession(self.window, [self.source], mode="always")
        self.assertNotIn("observe_plot", unsupported.available())
        self.assertEqual(unsupported.call("observe_plot", self.args)["error_code"], "not_authorized")
        self.session.confirm = Mock(return_value=True)
        self.session.update([self.source], None, "always")
        self.approve.return_value = False
        result = self.observe(indices=[4])
        self.approve.assert_not_called()
        self.assertTrue(self.session.take_image(result["image_id"]).startswith(b"\x89PNG"))
        with self.assertRaisesRegex(Rejected, "revoked"):
            self.session.take_image(result["image_id"])
        denied = self.session.call("observe_plot", dict(self.args, source_id="other"))
        self.assertEqual(denied["error_code"], "not_authorized")
        self.session.update([self.source], None, "ask")
        self.assertEqual(self.session.call("observe_plot", self.args)["error_code"], "image_declined")
        self.approve.assert_called_once()
        self.session.confirm.assert_not_called()

    def test_preview_denial_and_revocation_during_confirmation(self):
        self.assertNotIn("observe_plot", AgentSession(self.window, [self.source]).available())
        self.session.update([self.source], None, "ask")
        pending = self.observe(indices=[1])
        self.approve.return_value = False
        result = self.session.call("observe_plot", dict(self.args, indices=[0]))
        self.assertEqual(result, dict(ok=False, error_code="image_declined"))
        self.assertNotIn("observe_plot", self.session.available())
        with self.assertRaisesRegex(Rejected, "revoked"):
            self.session.take_image(pending["image_id"])
        self.session = AgentSession(self.window, [self.source], mode="ask",
                                    approve_image=lambda *_: self.session.revoke() or True)
        self.assertEqual(self.session.call("observe_plot", dict(self.args, indices=[0]))["error_code"], "revoked")

    def test_revision_change_during_preview_blocks_attachment(self):
        self.session.update([self.source], None, "ask")

        def change_source(png, page):
            self.workspace.current_spec().params["revision_test"] = True
            return True

        self.approve.side_effect = change_source
        self.assertEqual(self.session.call("observe_plot", dict(self.args, indices=[4])),
                         dict(ok=False, error_code="stale_target", field="revision", reason="page_changed",
                              executed=False, requires_user=True,
                              next_action="页面范围或处理状态已变，请重新核对页面再定位。",
                              hint="页面或输入已变化，请重新核对当前页面后再继续。"))

    def test_curve_without_raw_values_and_background_plot_without_switching_sources(self):
        curve = self.session.call("create_result", dict(self.target, action="energy_dos", request_id="curve"))
        self.assertTrue(curve["ok"], curve)
        target = dict(self.target, page_id=self.workspace.current_page_id)
        page = self.session.call("describe_page", target)
        chart = self.session.call("observe_plot", dict(target, revision=page["revision"]))
        self.assertTrue(chart["ok"], chart)
        self.assertEqual(chart["curve_count"], 1)
        self.assertNotIn("y_data", json.dumps(chart))
        other = self.root / "other.npz"
        write_pocket_source(other, seed=5)
        self.assertTrue(self.window.load_data(str(other)))
        self.window.core.source_identity.future.result(timeout=20)
        focus = self.workspace.current_page_id
        active = self.window.source_manager.active_id
        self.assertNotEqual(active, self.source)
        self.args["revision"] = self.session.call("describe_page", self.target)["revision"]
        self.observe(indices=[4])
        self.assertEqual(self.window.source_manager.active_id, active)
        self.assertEqual(self.workspace.current_page_id, focus)

    def test_two_dimensional_page_and_background_source(self):
        result = self.session.call("create_result", dict(self.target, action="slice_xy", request_id="slice"))
        self.assertTrue(result["ok"], result)
        target = dict(self.target, page_id=self.workspace.current_page_id)
        page = self.session.call("describe_page", target)
        result = self.session.call("observe_plot", dict(target, revision=page["revision"]))
        self.assertTrue(result["ok"], result)
        self.assertEqual(result["panels"][0]["normal"], "E")
        self.args["revision"] = self.session.call("describe_page", self.target)["revision"]
        self.observe(plane="yz", indices=[2])
        self.assertEqual(self.workspace.current_page_id, target["page_id"])

    def test_stdio_returns_exactly_the_approved_map(self):
        isolated_agent(self.window, self.root)
        self.window.open_agent()
        dialog = self.window.agent_dialog
        dialog._toggle_source(self.source, True)
        for mode in ("ask", "auto", "always"):
            with self.subTest(mode=mode):
                dialog.mode.setCurrentIndex(dialog.mode.findData(mode))
                self.app.processEvents()
                self.check_stdio_image(dialog, mode)

    def check_stdio_image(self, dialog, mode):
        dialog._enable()
        server = json.loads(dialog.external_state()[1])["mcpServers"]["bandscope"]
        messages = [
            dict(id=0, method="initialize", params={"clientInfo": {"name": "fixture"}}),
            dict(method="notifications/initialized"),
            dict(id=1, method="tools/call", params=dict(
                name="observe_plot", arguments=dict(self.args, indices=[0, 1, 2, 3, 4, 5]))),
        ]
        with patch.object(dialog, "_confirm", return_value=True) as confirm, \
                patch.object(dialog, "_approve_mcp", wraps=dialog._approve_mcp) as approve, \
                ThreadPoolExecutor(max_workers=1) as reader, \
                subprocess.Popen([server["command"], *server["args"]], stdin=subprocess.PIPE,
                                 stdout=subprocess.PIPE, stderr=subprocess.PIPE) as proc:
            try:
                for message in messages:
                    proc.stdin.write(json.dumps(dict(message, jsonrpc="2.0")).encode() + b"\n")
                proc.stdin.flush()
                replies = reader.submit(lambda: [proc.stdout.readline() for _ in range(2)])
                deadline = time.monotonic() + 15
                while not replies.done() and time.monotonic() < deadline:
                    self.app.processEvents()
                    time.sleep(.01)
                self.assertTrue(replies.done())
                response = json.loads(replies.result()[1])
                caption, image = response["result"]["content"]
                self.assertEqual(len(json.loads(caption["text"])["panels"]), 6)
                png = base64.b64decode(image["data"])
                self.assertTrue(png.startswith(b"\x89PNG"))
                self.assertIn("fixture", confirm.call_args_list[0].args[0])
                if mode in ("auto", "always"):
                    confirm.assert_called_once()  # Pairing is still mandatory.
                    approve.assert_not_called()
                else:
                    self.assertEqual(confirm.call_count, 2)
                    self.assertIn("fixture", confirm.call_args.args[0])
                    self.assertIn("请求发送图片", confirm.call_args.args[0])
                    self.assertFalse(confirm.call_args.kwargs["preview"].isNull())
                    self.assertEqual(png, approve.call_args.kwargs["png"])
                self.assertNotIn("base64", json.dumps(dialog.current.to_dict()))
            finally:
                dialog._disconnect()
                proc.kill()

    def test_dialog_shows_pixels_before_one_shot_send_and_keeps_history_text_only(self):
        self.check_dialog_images("auto", [])

    def test_ask_shows_one_card_per_plot_including_follow_up(self):
        self.check_dialog_images("ask", [(True, False), (True, True)])

    def test_always_sends_both_plots_without_a_dialog_or_card(self):
        self.check_dialog_images("always", [])

    def check_dialog_images(self, mode, expected):
        config = isolated_agent(self.window, self.root)
        config.store.save(Provider(ProviderStore.new_id(), "DeepSeek", ENDPOINT, MODEL, "test-only"))
        config.reload()
        with patch("bandscope.ui.agent_dialog.list_models", return_value=[MODEL]):
            self.window.open_agent()
        dialog = self.window.agent_dialog
        dialog._toggle_source(self.source, True)
        dialog.mode.setCurrentIndex(dialog.mode.findData(mode))
        self.app.processEvents()
        dialog.prompt.setPlainText("查看切片")
        bodies, approvals = [], []
        original = Turn.request

        def transport(settings, body, timeout, on_delta):
            bodies.append(json.loads(json.dumps(body)))
            if len(bodies) <= 2:
                if len(bodies) == 1:
                    args = dict(self.args, indices=[4])
                else:
                    last = body["messages"][-1]
                    content = last["content"]
                    if isinstance(content, list):
                        text = next((item.get("text", "") for item in content
                                     if item.get("type") == "text"), "")
                    else:
                        text = content
                    caption = json.loads(text)
                    args = dict(self.args, image_id=caption["image_id"], region=[.3, .2, .6, .5])
                call = dict(id=f"call_{len(bodies)}", type="function",
                            function=dict(name="observe_plot", arguments=json.dumps(args)))
                return {"choices": [{"message": {"content": "", "role": "assistant", "tool_calls": [call]}}]}
            return {"choices": [{"message": {"content": "ok"}}]}

        def approve_pending():
            controller = dialog.controller
            for card_id in list(controller.snapshot().get("pending_cards") or []):
                record = controller._permission_cards.get(card_id)
                card = controller._cards.get(card_id)
                if record and record.get("status") == "open" and card \
                        and card.get("kind") == "permission":
                    approvals.append((card.get("id"), card.get("details")))
                    controller.approve(card_id)

        def request(turn, on_delta=None):
            return original(turn, on_delta, transport)

        with patch.object(Turn, "request", request):
            self.assertTrue(dialog.start())
            deadline = time.monotonic() + 10
            while time.monotonic() < deadline:
                approve_pending()
                self.app.processEvents()
                if dialog.controller.snapshot()["state"] in ("done", "stopped", "paused") \
                        and dialog.controller._request is None:
                    break
                time.sleep(.01)
        self.assertEqual(dialog.controller.snapshot()["state"], "done")
        self.assertEqual(len(approvals), len(expected))
        permission_cards = [card for card in dialog.controller._cards.values()
                            if card.get("kind") == "permission"]
        self.assertEqual(len(permission_cards), len(expected))
        for card in permission_cards:
            self.assertEqual(card["title"], "发送图像给模型")
            self.assertEqual(card["status"], "approved")
            self.assertTrue(card["preview"].get("image"))
        pixmaps = [label for label in dialog.feed.findChildren(QLabel)
                   if label.pixmap() is not None and not label.pixmap().isNull()]
        self.assertEqual(len(pixmaps), len(expected))
        approval_names = [e["name"] for e in dialog.controller._ensure_session().entries
                          if e.get("kind") == "approval"]
        self.assertEqual(approval_names, ["observe_plot"] * len(expected))
        self.assertEqual(len(bodies), 3)
        self.assertEqual(json.dumps(bodies[2]).count("data:image"), 1)
        image = bodies[1]["messages"][-1]["content"][1]["image_url"]["url"]
        self.assertTrue(base64.b64decode(image.split(",")[1]).startswith(b"\x89PNG"))
        self.assertNotIn("base64", json.dumps(dialog.current.to_dict()))
        for path in (self.root / "sessions").glob("*.json"):
            self.assertNotIn("base64", path.read_text(encoding="utf-8"))
