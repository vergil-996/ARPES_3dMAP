"""真实制作工程、工作副本与两条会话的冲突对照。"""
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
import unittest
from unittest.mock import patch

from PyQt5.QtWidgets import QApplication

from bandscope.builtin.agent.credentials import Provider
from bandscope.kernel.lifecycle import KernelRuntime
from bandscope.kernel.projects import compute_tree_digest


PID = "lab_isolation"
SOURCE = """from bandscope.contracts.plugin import BandScopePlugin

class Plugin(BandScopePlugin):
    def activate(self, ctx):
        self.marker = 'original'
"""


class ProjectConflictTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        self.kernel = KernelRuntime(data_root=root / "data")
        self.addCleanup(self.kernel.shutdown)
        boot = self.kernel.boot()
        self.assertTrue(boot.healthy, boot.to_dict())
        agent = self.kernel.active_instance("builtin.agent")
        self.rt = agent.plugin.runtime
        self.rt.set_authorization_level("ask")
        self.rt.confirm_callback = lambda prompt: True
        self.service = self.rt.projects
        self.store = self.service.store
        self.a = self.rt.create_session("原工程", work_mode="authoring")
        self.b = self.rt.create_session("另一个会话", work_mode="authoring", activate=True)
        manifest = {
            "manifest_version": 2, "api_version": "2.0", "requires_app": ">=2.3.0,<3.0.0",
            "name": "横轴积分", "id": PID, "entry_point": "entry:Plugin", "version": "0.1.0",
            "contributes": {"agent_tools": [PID + ":run"]},
        }
        created = self.service.write_file(PID, "plugin.json", json.dumps(manifest))
        self.assertTrue(created["ok"], created)
        self.assertTrue(self.service.write_file(PID, "entry.py", SOURCE, created["project_digest"])["ok"])
        selected = self.service.set_action_scope(
            PID, PID + ":run", "external", baseline=self.store.digest(PID),
            access=agent.context.get_service("kernel.action_access"),
        )
        self.assertTrue(selected["ok"], selected)
        self.a.project_id = self.b.project_id = PID
        self.original = self.store.digest(PID)

    def _call(self, session, name, args, **options):
        return self.rt.execute_tool(name, args, session_id=session.id, **options)

    def _claim(self):
        r = self._call(self.a, "write_project_file", {
            "project_id": PID, "path": "owner.txt", "baseline": self.original,
            "content": "keep", "request_id": "owner",
        }, task_id="owner-task")
        self.assertTrue(r["ok"], r)
        self.original = r["project_digest"]

    def _write(self, **overrides):
        return {"project_id": PID, "path": "other.txt", "content": "branch",
                "baseline": self.original, "request_id": "writer", **overrides}

    def _unchanged(self):
        self.assertEqual(self.store.digest(PID), self.original)
        self.assertEqual(self.a.project_id, PID)
        self.assertEqual(self.b.project_id, PID)
        self.assertEqual([item.plugin_id for item in self.store.list()], [PID])

    def _isolated(self, result):
        self.assertTrue(result.get("ok") and result.get("forked_draft"), result)
        draft = result["project_id"]
        self.assertNotEqual(draft, PID)
        self.assertEqual((self.a.project_id, self.b.project_id), (PID, draft))
        self.assertEqual(self.rt.sessions_store.load(self.b.id).project_id, draft)
        self.assertEqual(self.store.digest(PID), self.original)
        self.assertEqual(self.store.digest(draft), result["project_digest"])
        self.assertEqual(self.store.get(PID).manifest.action_access[PID + ":run"], "external")
        info = self.store.get(draft)
        self.assertEqual(info.manifest.id, draft)
        self.assertEqual(info.manifest.action_access_version, 1)
        self.assertFalse(info.manifest.action_access)
        self.assertIn("草稿", info.name)
        card = self.service.card_summary(draft)
        self.assertEqual(card["source_project_id"], PID)
        self.assertEqual(card["source_digest"], self.original)
        self.assertEqual(card["test"]["state"], "not_run")
        self.assertIsNone(self.kernel.active_instance(draft))
        return draft

    def test_probe_has_no_side_effect_and_force_cannot_overwrite(self):
        self._claim()
        for _ in range(2):
            result = self.rt.conflict_block(self.b.id, "write_project_file", self._write())
            self.assertEqual(result["conflict_action"], "fork_draft")
            self._unchanged()
        r = self._call(self.b, "write_project_file", self._write(), conflict_override=True)
        draft = self._isolated(r)
        self.assertEqual(self.service.read_file(draft, "other.txt")["content"], "branch")
        self.assertFalse(self.service.read_file(PID, "other.txt")["ok"])
        self.rt.clear_task_artifacts(self.a.id, "owner-task")
        for name in ("write_project_file", "delete_project_file", "reload_project"):
            args = self._write(request_id="late-" + name)
            if name == "delete_project_file":
                args.pop("content")
                args["path"] = "owner.txt"
            elif name == "reload_project":
                args = {"project_id": PID}
            late = self._call(self.b, name, args)
            self.assertFalse(late["ok"], late)
            self.assertIs(late["executed"], False)
        self.assertEqual(self.store.digest(PID), self.original)
        follow = self._call(self.b, "write_project_file", self._write(
            request_id="continue", project_id=draft, baseline=r["project_digest"], content="next"
        ))
        self.assertTrue(follow["ok"], follow)
        self.assertEqual(self.service.read_file(draft, "other.txt")["content"], "next")
        self.assertEqual(len(self.store.list()), 2)

    def test_edit_against_active_trial_keeps_instance_after_task_ends(self):
        r = self._call(self.a, "load_project", {"project_id": PID}, task_id="owner-task")
        self.assertTrue(r["ok"], r)
        instance = self.kernel.active_instance(PID)
        self.rt.clear_task_artifacts(self.a.id, "owner-task")
        edit = {"project_id": PID, "path": "entry.py", "request_id": "edit",
                "baseline": self.store.file_digest(PID, "entry.py"),
                "edits": [{"old_text": "original", "new_text": "only-in-draft"}]}
        draft = self._isolated(self._call(self.b, "edit_project_file", edit))
        self.assertIn("only-in-draft", self.service.read_file(draft, "entry.py")["content"])
        self.assertEqual(self.service.read_file(PID, "entry.py")["content"], SOURCE)
        self.assertIs(self.kernel.active_instance(PID), instance)
        self.assertEqual(instance.plugin.marker, "original")
        self.assertEqual(compute_tree_digest(instance.directory), self.original)

    def test_delete_affects_only_the_isolated_copy(self):
        self._claim()
        args = self._write(path="owner.txt", baseline=self.store.file_digest(PID, "owner.txt"))
        args.pop("content")
        draft = self._isolated(self._call(self.b, "delete_project_file", args))
        self.assertFalse(self.service.read_file(draft, "owner.txt")["ok"])
        self.assertEqual(self.service.read_file(PID, "owner.txt")["content"], "keep")

    def test_manifest_edit_cannot_copy_authority_or_revive_an_old_connection(self):
        self._claim()
        self.rt.confirm_mcp_pair = lambda prompt: True
        client = self.rt._approve_mcp_client("local")
        self.assertTrue(client.active)
        old = self.service.read_file(PID, "plugin.json")
        manifest = json.loads(old["content"])
        manifest["description"] = "更新说明"
        args = self._write(path="plugin.json", content=json.dumps(manifest), baseline=old["file_digest"])
        draft = self._isolated(self._call(self.b, "write_project_file", args))
        self.assertFalse(client.active)
        self.assertEqual(self.store.get(draft).description, "更新说明")
        self.assertEqual(self.store.get(draft).manifest.action_access, {})
        self.b.project_id = PID
        self.assertFalse(client.available())
        self.assertTrue(self.service.remove_project(draft)["ok"])
        self.assertFalse((self.store.root / ".drafts" / (draft + ".json")).exists())
        self._unchanged()

    def test_missing_stale_or_unbound_input_never_creates_a_draft(self):
        self._claim()
        for baseline in ("", "0" * 64):
            r = self._call(self.b, "write_project_file", self._write(baseline=baseline))
            self.assertFalse(r["ok"], r)
            self.assertIs(r["executed"], False)
            self._unchanged()
        self.b.project_id = ""
        r = self._call(self.b, "write_project_file", self._write())
        self.assertFalse(r["ok"], r)
        self.assertFalse(self.b.project_id)
        self.assertEqual(self.store.digest(PID), self.original)
        self.assertEqual(len(self.store.list()), 1)

    def test_recheck_authorization_and_source_just_before_publication(self):
        self._claim()
        original_import = self.store.import_folder
        for change in ("auth", "binding", "cancel", "source", "restart", "task"):
            with self.subTest(change=change):
                cancelled = Event()

                def changed(*args, **kwargs):
                    check = kwargs["before_publish"]

                    def interrupt():
                        if change == "auth":
                            self.rt.set_authorization_level("ask")
                        elif change == "binding":
                            self.rt.bump_binding_generation(self.b.id)
                        elif change == "cancel":
                            cancelled.set()
                        elif change in ("task", "restart"):
                            self.rt.clear_task_artifacts(self.b.id, "draft-task")
                            if change == "restart":
                                self.rt.start_conflict_task(self.b.id, "draft-task")
                        else:
                            self.original = self.store.write_file(PID, "owner.txt", "new").project_digest
                        check()

                    return original_import(*args, **dict(kwargs, before_publish=interrupt))

                with patch.object(self.store, "import_folder", changed):
                    result = self._call(self.b, "write_project_file", self._write(request_id=change),
                                        cancel_token=cancelled, task_id="draft-task")
                self.assertFalse(result["ok"], result)
                self.assertEqual(result["error_code"], {
                    "auth": "revoked", "binding": "revoked", "cancel": "cancelled", "source": "conflict",
                    "task": "task_stopped", "restart": "task_stopped",
                }[change])
                self._unchanged()

    def test_mcp_project_grant_cannot_authorize_another_plugin(self):
        self._claim()
        self.rt.confirm_mcp_pair = lambda prompt: True
        client = self.rt._approve_mcp_client("isolated")
        self.assertIsNotNone(client)
        read = client.call("read_project_file", {"project_id": PID, "path": "owner.txt"})
        self.assertTrue(read["ok"], read)
        result = client.call("write_project_file", self._write(
            path="owner.txt", baseline=read["file_digest"]
        ))
        self.assertFalse(result["ok"], result)
        self.assertIs(result["executed"], False)
        self.assertEqual(client.project_id, PID)
        self._unchanged()

    def test_only_successful_mutations_keep_their_own_project_claim(self):
        bad = self._write(baseline="0" * 64)
        failed = self._call(self.a, "write_project_file", bad, task_id="first")
        self.assertEqual(failed["error_code"], "conflict", failed)
        self._unchanged()
        success = self._call(self.b, "write_project_file", self._write(), task_id="second")
        self.assertTrue(success["ok"], success)
        self.assertFalse(success.get("forked_draft"))
        self.original = success["project_digest"]
        failed = self._call(self.b, "write_project_file", dict(bad, request_id="later"), task_id="second")
        self.assertEqual(failed["error_code"], "conflict", failed)
        # 失败只撤回本次预占，B 的上一次成功写入仍应受到保护。
        other = self._call(self.a, "write_project_file", self._write(path="mine.txt"), task_id="first")
        self.assertTrue(other.get("forked_draft"), other)
        self.assertEqual(self.store.digest(PID), self.original)

    def test_trial_permission_cannot_outlive_binding_authority_task_or_cancellation(self):
        for change, code in (("binding", "not_authorized"), ("auth", "not_authorized"),
                             ("restart", "task_stopped"), ("cancel", "cancelled")):
            with self.subTest(change=change):
                token = Event()
                self.rt.start_conflict_task(self.a.id, change)
                seen = []

                def confirm(prompt):
                    if prompt["kind"] == "plugin_trial_confirm":
                        seen.append(prompt["project_id"])
                        if change == "binding":
                            for pid in ("", PID):
                                self.a.project_id = pid
                                self.rt.bump_binding_generation(self.a.id)
                        elif change == "auth":
                            self.rt.set_authorization_level("auto")
                            self.rt.set_authorization_level("ask")
                        elif change == "restart":
                            self.rt.clear_task_artifacts(self.a.id, change)
                            self.rt.start_conflict_task(self.a.id, change)
                        else:
                            token.set()
                    return True

                self.rt.confirm_callback = confirm
                result = self._call(self.a, "load_project", {"project_id": PID}, task_id=change, cancel_token=token)
                self.assertEqual(seen, [PID])
                self.assertEqual(result.get("error_code"), code, result)
                self.assertIs(result["executed"], False)
                self.assertIsNone(self.kernel.active_instance(PID))
        self.rt.confirm_callback = lambda prompt: True
        approved = self._call(self.b, "load_project", {"project_id": PID})
        self.assertTrue(approved["ok"], approved)
        instance = self.kernel.active_instance(PID)

        def detach(prompt):
            self.b.project_id = ""
            self.rt.bump_binding_generation(self.b.id)
            return True

        self.rt.confirm_callback = detach
        denied = self._call(self.b, "reload_project", {"project_id": PID})
        self.assertEqual(denied.get("error_code"), "not_authorized", denied)
        self.assertIs(self.kernel.active_instance(PID), instance)

    def test_same_name_live_mcp_peers_do_not_share_editor_or_trial_ownership(self):
        self.rt.confirm_mcp_pair = lambda prompt: True
        owner = self.rt._approve_mcp_client("local")
        peer = self.rt._approve_mcp_client("local")
        file = {"project_id": PID, "path": "entry.py"}
        read = owner.call("read_project_file", file)
        written = owner.call("write_project_file", self._write(
            path="entry.py", content=SOURCE + "# owner\n", baseline=read["file_digest"],
        ))
        self.assertTrue(written["ok"], written)
        self.original = written["project_digest"]
        current = peer.call("read_project_file", file)
        self.assertTrue(current["complete"], current)
        attempt = self._write(path="entry.py", baseline=current["file_digest"], request_id="denied")
        denied = peer.call("write_project_file", attempt)
        self.assertEqual(denied.get("reason"), "project_conflict", denied)
        trial = {"project_id": PID, "confirmed_content_sha256": self.original}
        loaded = owner.call("load_project", trial)
        self.assertTrue(loaded["ok"], loaded)
        instance = self.kernel.active_instance(PID)
        self.rt.clear_task_artifacts(self.b.id, self.b.id)
        self.rt.start_conflict_task(self.b.id, self.b.id)
        for name, args in (("reload_project", trial), ("write_project_file", dict(attempt, request_id="denied2"))):
            denied = peer.call(name, args)
            self.assertEqual(denied.get("reason"), "project_conflict", denied)
            self.assertIs(denied["executed"], False)
        self.assertIs(self.kernel.active_instance(PID), instance)
        self._unchanged()
        live = owner.call("reload_project", trial)
        self.assertTrue(live["ok"], live)

    def test_revoked_mcp_trial_requires_fresh_grant_in_same_session_and_new_file_read(self):
        self.rt.confirm_mcp_pair = lambda prompt: True
        owner = self.rt._approve_mcp_client("local")
        file = {"project_id": PID, "path": "entry.py"}
        read = owner.call("read_project_file", file)
        loaded = owner.call("load_project", {"project_id": PID, "confirmed_content_sha256": self.original})
        self.assertTrue(loaded["ok"], loaded)
        owner.revoke()
        self.assertEqual(owner.call("read_project_file", file)["error_code"], "revoked")
        self.rt.clear_task_artifacts(self.b.id, self.b.id)
        self.rt.start_conflict_task(self.b.id, self.b.id)
        self.rt.switch_session(self.a.id)
        other = self.rt._approve_mcp_client("local")
        self.assertTrue(other.call("read_project_file", file)["complete"])
        attempt = self._write(path="entry.py", content=SOURCE + "# next\n", baseline=read["file_digest"])
        denied = other.call("write_project_file", attempt)
        self.assertEqual(denied.get("reason"), "project_conflict", denied)
        self.rt.switch_session(self.b.id)
        fresh = self.rt._approve_mcp_client("local")
        denied = fresh.call("write_project_file", dict(attempt, request_id="old-baseline"))
        self.assertEqual(denied.get("reason"), "complete_file_read_required", denied)
        self._unchanged()
        current = fresh.call("read_project_file", file)
        written = fresh.call("write_project_file", dict(attempt, request_id="fresh", baseline=current["file_digest"]))
        self.assertTrue(written["ok"], written)
        self.assertEqual(self.service.read_file(PID, "entry.py")["content"], attempt["content"])
        self.assertEqual(self.kernel.active_instance(PID).plugin.marker, "original")

    def test_trial_replacement_requires_matching_one_time_confirmation(self):
        args = {"project_id": PID}
        self.assertTrue(self._call(self.a, "load_project", args)["ok"])
        instance = self.kernel.active_instance(PID)
        self.assertFalse(self._call(self.b, "reload_project", args, conflict_override=True)["ok"])
        blocked = self._call(self.b, "reload_project", args)
        self.assertEqual(blocked["conflict_action"], "ask", blocked)
        self.assertIs(self.kernel.active_instance(PID), instance)
        self.store.write_file(PID, "owner.txt", "modified")
        refused = self._call(self.b, "reload_project", args, conflict_override=True)
        self.assertEqual(refused["error_code"], "content_changed")
        self.assertIs(self.kernel.active_instance(PID), instance)
        self.assertEqual(self._call(self.b, "reload_project", args)["conflict_action"], "ask")
        confirmed = self._call(self.b, "reload_project", args, conflict_override=True)
        self.assertTrue(confirmed["ok"], confirmed)
        self.assertIsNot(self.kernel.active_instance(PID), instance)
        self.assertFalse(self._call(self.b, "reload_project", args, conflict_override=True)["ok"])

    def test_controller_trial_choice_can_decline_then_approve_without_replaying(self):
        self.assertTrue(self._call(self.a, "load_project", {"project_id": PID})["ok"])
        before = self.kernel.active_instance(PID)
        self.rt.confirm_callback = None
        self.rt.config.set_unsaved(Provider("a" * 16, "offline", "http://localhost", "offline", ""))
        ctrl = self.rt.controller(self.b.id)

        for choice in ("decline", "text", "apply"):
            responses = [
                {"role": "assistant", "content": "", "tool_calls": [
                    {"id": "switch-" + choice, "type": "function", "function": {
                        "name": "reload_project", "arguments": json.dumps({"project_id": PID})}}
                ]},
                {"role": "assistant", "content": "已收到决定。"},
            ]

            def offline(settings, body, timeout, on_delta=None):
                return {"choices": [{"message": responses.pop(0)}]}

            ctrl.transport = offline
            self.assertTrue(ctrl.send("试用当前工程。")["ok"])
            decisions = []
            for _ in range(4):
                state = ctrl.wait_idle()
                if state == "idle":
                    break
                self.assertIn(state, ("waiting_permission", "waiting_question"))
                hold = ctrl.cards[ctrl._held_call["card_id"]]
                self.assertIs(self.kernel.active_instance(PID), before)
                decisions.append(hold["kind"])
                if state == "waiting_permission":
                    ctrl.approve_permission(hold["card_id"])
                else:
                    self.assertEqual(hold["conflict_action"], "ask")
                    if choice == "text":
                        self.assertTrue(ctrl.send("不执行")["ok"])
                    else:
                        self.assertTrue(ctrl.choice_action(hold["card_id"], {"option": choice})["ok"])
            self.assertEqual(ctrl.state, "idle", decisions)
            self.assertEqual(decisions.count("choice"), 1, decisions)
            self.assertEqual(self.kernel.active_instance(PID) is before, choice != "apply", decisions)
