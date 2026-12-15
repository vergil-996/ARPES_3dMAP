"""Blank-view requests must be refused unless the user already asked to copy the page."""
import os
import tempfile
import threading
import unittest
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PyQt5.QtWidgets import QApplication

from bandscope.app.agent_operations import AgentSession
from bandscope.agent.intent import BLANK_VIEW_MESSAGE, BLANK_VIEW_NEXT_ACTION, blank_view_request
from tests.integration.test_agent_task_controller import Harness, answer
from tests.support.view_recipe import control_window, synthetic_npz


class BlankViewGuard(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.window = w = control_window()
        self.addCleanup(w.close)
        filename = self.root / "blank_view.npz"
        synthetic_npz(filename, seed=3)
        self.assertTrue(w.load_data(str(filename)))
        w.core.source_identity.future.result(timeout=15)
        self.sid = w.source_manager.active_id
        self.pid = w.left_workspace.current_spec().page_id
        self.session = AgentSession(w, [self.sid], self.root, mode="always")
        self.target = {"source_id": self.sid, "page_id": self.pid}

    def view_counts(self):
        source = self.window.source_manager.get(self.sid)
        return len(self.window.left_workspace.view_order), len(source.page_ids)

    def test_blank_request_refused_then_confirm_or_normal_message_copies(self):
        w = self.window
        before_views, before_pages = self.view_counts()
        self.session.last_user_text = "帮我用空白视图做一个按钮"
        refused = self.session.call("manage_view", dict(self.target, action="new",
                                                         request_id="blank-1"))
        self.assertFalse(refused["ok"], refused)
        self.assertEqual(refused["error_code"], "blank_view_unsupported")
        self.assertIs(refused["executed"], False)
        self.assertIs(refused["requires_user"], True)
        self.assertEqual(refused["message"], BLANK_VIEW_MESSAGE)
        self.assertEqual(refused["hint"], BLANK_VIEW_MESSAGE)
        self.assertEqual(refused["next_action"], BLANK_VIEW_NEXT_ACTION)
        self.assertIn("没有空白视图", refused["message"])
        self.assertIn("confirm=true", refused["next_action"])
        self.assertEqual(self.view_counts(), (before_views, before_pages))

        # After the user agrees, the model passes confirm=true and the copy proceeds.
        self.session.last_user_text = "可以，就用当前页复制吧"
        copied = self.session.call("manage_view", dict(self.target, action="new",
                                                       confirm=True, request_id="blank-2"))
        self.assertTrue(copied["ok"], copied)
        self.assertEqual(copied["view_count"], before_views + 1)
        self.assertEqual(self.view_counts(), (before_views + 1, before_pages + 1))

        # Normal conversation (no blank-view intent) is never blocked.
        self.session.last_user_text = "复制当前页面再开一个视图"
        normal = self.session.call("manage_view", dict(self.target, action="new",
                                                       request_id="blank-3"))
        self.assertTrue(normal["ok"], normal)
        self.assertEqual(normal["view_count"], before_views + 2)
        self.assertEqual(self.view_counts(), (before_views + 2, before_pages + 2))


    def test_multiturn_unrelated_answer_keeps_refusal_even_with_confirm(self):
        w = self.window
        before_views, before_pages = self.view_counts()
        self.session.blank_view_requested = True
        self.session.blank_view_consented = False
        self.session.last_user_text = "我再想想别的，稍后告诉你"
        refused = self.session.call("manage_view", dict(
            self.target, action="new", confirm=True, request_id="sticky-1"))
        self.assertFalse(refused["ok"], refused)
        self.assertEqual(refused["error_code"], "blank_view_unsupported")
        self.assertIs(refused["executed"], False)
        self.assertEqual(self.view_counts(), (before_views, before_pages))
        self.session.last_user_text = "可以，复制吧"
        self.session.blank_view_consented = True
        copied = self.session.call("manage_view", dict(
            self.target, action="new", confirm=True, request_id="sticky-2"))
        self.assertTrue(copied["ok"], copied)
        self.assertEqual(self.view_counts(), (before_views + 1, before_pages + 1))

    def test_negated_blank_view_message_is_not_blocked(self):
        before_views, before_pages = self.view_counts()
        session = AgentSession(self.window, [self.sid], self.root, mode="always")
        session.last_user_text = "不要空白视图，直接复制当前页"
        self.assertFalse(blank_view_request(session.last_user_text))
        copied = session.call("manage_view", dict(
            self.target, action="new", request_id="negated-1"))
        self.assertTrue(copied["ok"], copied)
        self.assertEqual(self.view_counts(), (before_views + 1, before_pages + 1))


class ControllerBlankViewGuard(Harness):
    def slow_answer(self, started, release, text="稍后完成"):
        def respond(body):
            started.set()
            release.wait(10)
            return answer(text)
        return respond

    def test_request_unrelated_consent_sticky_and_confirm_cannot_bypass(self):
        started, release = threading.Event(), threading.Event()
        self.addCleanup(release.set)
        self.transport.push(self.slow_answer(started, release))
        self.send("开始任务")
        self.assertTrue(self.settle(lambda: self.controller._request is not None))
        self.assertTrue(started.wait(5))
        self.assertTrue(self.controller.send("帮我用空白视图做一个按钮"))
        self.assertTrue(self.controller._blank_view_requested)
        self.assertFalse(self.controller._blank_view_consented)
        self.assertTrue(self.controller.send("我再想想别的，稍后告诉你"))
        self.assertFalse(self.controller._blank_view_consented)
        self.controller._sync_intent_guards()
        grant = self.controller._grant
        self.assertTrue(grant.blank_view_requested)
        self.assertFalse(grant.blank_view_consented)
        target = {"source_id": "s1", "page_id": "p1"}
        refused = grant.call("manage_view", dict(
            target, action="new", confirm=True, request_id="blank-c1"))
        self.assertEqual(refused.get("error_code"), "blank_view_unsupported", refused)
        self.assertIs(refused.get("executed"), False)
        self.assertTrue(self.controller.send("可以，复制吧"))
        self.assertTrue(self.controller._blank_view_consented)
        self.controller._sync_intent_guards()
        self.assertTrue(grant.blank_view_consented)
        allowed = grant.call("manage_view", dict(
            target, action="new", confirm=True, request_id="blank-c2"))
        self.assertNotEqual(allowed.get("error_code"), "blank_view_unsupported", allowed)
        release.set()
        self.settle(lambda: self.controller._request is None)

    def test_request_question_word_is_not_consent_and_follow_up_consents(self):
        started, release = threading.Event(), threading.Event()
        self.addCleanup(release.set)
        self.transport.push(self.slow_answer(started, release))
        self.send("开始任务")
        self.assertTrue(self.settle(lambda: self.controller._request is not None))
        self.assertTrue(started.wait(5))
        self.assertTrue(self.controller.send("帮我新建空白视图可以吗"))
        self.assertTrue(self.controller._blank_view_requested)
        self.assertFalse(self.controller._blank_view_consented)
        self.controller._sync_intent_guards()
        grant = self.controller._grant
        grant.last_user_text = self.controller._latest_user_text()
        target = {"source_id": "s1", "page_id": "p1"}
        refused = grant.call("manage_view", dict(
            target, action="new", confirm=True, request_id="blank-q1"))
        self.assertEqual(refused.get("error_code"), "blank_view_unsupported", refused)
        self.assertTrue(self.controller.send("好的"))
        self.assertTrue(self.controller._blank_view_consented)
        self.controller._sync_intent_guards()
        grant.last_user_text = self.controller._latest_user_text()
        allowed = grant.call("manage_view", dict(
            target, action="new", confirm=True, request_id="blank-q2"))
        self.assertNotEqual(allowed.get("error_code"), "blank_view_unsupported", allowed)
        release.set()
        self.settle(lambda: self.controller._request is None)

    def test_successful_copy_clears_flags_and_next_new_needs_consent(self):
        started, release = threading.Event(), threading.Event()
        self.addCleanup(release.set)
        self.transport.push(self.slow_answer(started, release))
        self.send("开始任务")
        self.assertTrue(self.settle(lambda: self.controller._request is not None))
        self.assertTrue(started.wait(5))
        self.assertTrue(self.controller.send("帮我新建空白视图可以吗"))
        self.assertTrue(self.controller._blank_view_requested)
        self.controller._track_blank_view_user("好的")
        self.assertTrue(self.controller._blank_view_consented)
        self.controller._record_tool(
            "manage_view", {"source_id": "s1", "page_id": "p1", "action": "new"},
            {"ok": True, "page_id": "c" * 32, "summary": "copied"})
        self.assertFalse(self.controller._blank_view_requested)
        self.assertFalse(self.controller._blank_view_consented)
        self.controller._sync_intent_guards()
        grant = self.controller._grant
        grant.last_user_text = self.controller._latest_user_text()
        target = {"source_id": "s1", "page_id": "p1"}
        refused = grant.call("manage_view", dict(
            target, action="new", confirm=True, request_id="blank-q3"))
        self.assertEqual(refused.get("error_code"), "blank_view_unsupported", refused)
        self.assertIs(refused.get("executed"), False)
        release.set()
        self.settle(lambda: self.controller._request is None)

    def test_negated_request_does_not_arm_guard(self):
        self.transport.push(answer("好的，直接复制当前页"))
        self.send("不要空白视图，直接复制当前页")
        self.assertFalse(self.controller._blank_view_requested)
        self.assertFalse(self.controller._blank_view_consented)
        self.wait_state("done")


if __name__ == "__main__":
    unittest.main()
