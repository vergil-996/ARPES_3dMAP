"""Physical page copies and task-scoped conflict/consent checks, entirely offline."""
from __future__ import annotations

import json
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

import numpy as np
from PyQt5.QtWidgets import QApplication

from bandscope.builtin.agent import runtime_conflicts
from bandscope.kernel.lifecycle import KernelRuntime


class LiveConflictTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        (root / "settings").mkdir()
        (root / "settings/builtin.data.json").write_text(json.dumps({
            "derived_root": str(root / "derived"), "backend_mode": "CPU",
        }), encoding="utf-8")
        host = KernelRuntime(data_root=root, load_external_plugins=False)
        self.addCleanup(self.app.processEvents)
        self.addCleanup(host.shutdown)
        boot = host.boot()
        self.assertTrue(boot.ok and boot.healthy, boot.to_dict())
        self.rt = host.active_instance("builtin.agent").plugin.runtime
        self.rt.set_provider_store(SimpleNamespace(list=lambda: ([], None), get=lambda key: None))
        self.rt.config.model_fetcher = lambda *_: []
        self.rt.set_authorization_level("auto")
        self.ws = self.rt.workspace
        self.a = self.rt.create_session("first", persist=False)
        self.b = self.rt.create_session("second", activate=False, persist=False)
        self.sources = []
        for i in range(2):
            path = root / f"input-{i}.npz"
            np.savez(path, data=np.full((4, 5, 6), i + 1, dtype=np.float32),
                     kx=np.arange(4), ky=np.arange(5), energy=np.arange(6))
            load = self.rt.shell.execute_command("builtin.data.load_source", path=str(path),
                                                 auto_open=False, activate=False)
            self.assertTrue(load.ok and load.result.ok)
            self.sources.append(load.result.source_id)
        self.p, self.q, self.r = [self.page(i) for i in (0, 0, 1)]
        for session, page in ((self.a, self.p), (self.b, self.q)):
            self.rt.toggle_source(session.id, self.sources[0], True)
            self.assertTrue(self.rt.set_session_target(session.id, self.sources[0], page)["ok"])

    def page(self, source):
        receipt = self.ws.create_page("builtin:home", source_id=self.sources[source],
                                      title=f"private-{source}", params={"denoise_method": "none"},
                                      open_view=True, activate=True)
        self.assertTrue(receipt.ok, receipt)
        return receipt.page_id

    def call(self, session, name, args, task=None, **options):
        return self.rt.execute_tool(name, args, session_id=session.id, task_id=task or session.title,
                                    record_call=False, **options)

    def write(self, session, page, value, request="write", **options):
        return self.call(session, "operate_control", {
            "page_id": page, "control_id": "param:denoise_method", "value": value,
            "request_id": request,
        }, **options)

    def value(self, page):
        return self.ws.get_page(page).provenance["params"]["denoise_method"]

    def test_page_copy_and_retry_are_local_and_do_not_consume_a_view(self):
        self.assertTrue(self.write(self.a, self.p, "gaussian")["ok"])
        focus = self.ws.active_page().page_id
        views = len(self.ws.list_views())
        pages = len(self.ws.list_pages())
        second = self.write(self.b, self.q, "median")
        self.assertTrue(second.get("ok") and second.get("forked_page"), second)
        copy_id = second["page_id"]
        self.assertNotIn(copy_id, (self.p, self.q, self.r))
        self.assertEqual(self.value(copy_id), "median")
        self.assertEqual(self.value(self.p), "gaussian")
        self.assertEqual(self.value(self.q), "none")
        self.assertEqual(self.value(self.r), "none")
        self.assertEqual(self.a.target["page_id"], self.p)
        self.assertEqual(self.b.target["page_id"], copy_id)
        self.assertEqual(self.ws.active_page().page_id, focus)
        self.assertEqual(len(self.ws.list_views()), views)
        self.assertEqual(self.write(self.b, self.q, "median")["page_id"], copy_id)
        self.assertEqual(len(self.ws.list_pages()), pages + 1)
        self.assertEqual([n["to_page_id"] for n in self.rt.conflict_fork_notices()], [copy_id])

    def test_failed_isolation_does_not_apply_or_change_the_binding_and_probe_is_pure(self):
        self.assertTrue(self.write(self.a, self.p, "gaussian")["ok"])
        proxy = Mock(wraps=self.ws)
        proxy.duplicate_page.return_value = {"ok": False}
        args = {"page_id": self.q, "control_id": "param:denoise_method",
                "value": "median", "request_id": "resume"}
        with patch.object(self.rt, "workspace", proxy):
            for _ in range(2):
                probe = self.rt.conflict_block(self.b.id, "operate_control", args)
                self.assertEqual(probe["error_code"], "conflict_hold")
            proxy.duplicate_page.assert_not_called()
            waiting = self.call(self.b, "operate_control", args)
            self.assertEqual(waiting["error_code"], "conflict_hold")
            self.assertFalse(waiting["executed"])
            self.assertEqual(self.b.target["page_id"], self.q)
            self.assertEqual(self.value(self.q), "none")
            self.assertTrue(self.call(self.b, "describe_page", {"page_id": self.q})["ok"])
            self.rt.clear_task_artifacts(self.a.id, self.a.title)
            self.assertIsNone(self.rt.conflict_block(self.b.id, "operate_control", args))
            self.assertTrue(self.call(self.b, "operate_control", args)["ok"])
            self.assertEqual(self.value(self.q), "median")
            self.assertEqual(proxy.duplicate_page.call_count, 1)
        late = self.write(self.a, self.p, "late", "late")
        self.assertEqual(late["error_code"], "task_stopped")
        self.assertTrue(self.rt.start_conflict_task(self.a.id, self.a.title))
        self.rt.clear_task_artifacts(self.b.id, self.b.title)
        self.assertTrue(self.write(self.a, self.p, "resumed", "new")["ok"])

    def test_real_denoise_resolves_pinned_page_and_calibration_cannot_commit_across_pages(self):
        action = "builtin.denoise.apply_pipeline"
        first = self.call(self.a, action, {"nodes": [], "apply": False})
        self.assertTrue(first.get("ok"), first)
        self.assertEqual(first["page_id"], self.p)
        self.assertEqual(self.ws.active_page().page_id, self.r)
        before = len(self.ws.list_pages())
        target = {"page_id": self.q, "candidate_id": "no-real-candidate"}
        commit = "builtin.calibration:request_calibration_commit"
        with patch.object(self.rt, "_run_contribution", wraps=self.rt._run_contribution) as handler:
            for name, args in (
                (commit, target),
                ("run_plugin_action", {"tool_id": commit, "params": target, "request_id": "try"}),
            ):
                blocked = self.call(self.b, name, args)
                self.assertEqual(blocked["error_code"], "conflict_hold", blocked)
                self.assertFalse(blocked["executed"])
            handler.assert_not_called()
            self.assertEqual(len(self.ws.list_pages()), before)
            self.rt.clear_task_artifacts(self.a.id, self.a.title)
            stale = self.call(self.b, commit, target)
            self.assertFalse(stale["ok"])
            self.assertNotEqual(stale["error_code"], "conflict_hold")
            handler.assert_called_once()

    def test_scope_denials_redact_the_bound_page_and_never_substitute_another_source(self):
        denied = self.call(self.a, "inspect_controls", {"page_id": self.r})
        self.assertEqual(denied.get("reason"), "explicit_target_not_granted", str(denied)[:400])
        self.assertFalse(denied["executed"])
        self.assertIn("next_action", denied)
        self.a.target = None
        denied = self.call(self.a, "inspect_controls", {})
        self.assertEqual(denied["reason"], "implicit_target_not_granted")
        self.assertTrue(self.call(self.a, "inspect_controls", {"page_id": self.p})["ok"])
        self.rt.set_session_target(self.a.id, self.sources[1], self.r)
        self.rt.toggle_source(self.a.id, self.sources[1], False)
        denied = self.call(self.a, "inspect_controls", {})
        self.assertEqual(denied["reason"], "bound_target_revoked")
        for tool, args in (("get_workspace", {}), ("describe_page", {"page_id": self.p})):
            result = self.call(self.a, tool, args)
            self.assertTrue(result["ok"], result)
            self.assertIsNone(result.get("bound_target"))
            self.assertNotIn(self.r, str(result))
            self.assertNotIn(self.sources[1], str(result))
            self.assertNotIn("private-1", str(result))

    def test_errors_and_negative_authorizations_do_not_write(self):
        with patch.object(self.rt.conflicts, "decide", side_effect=RuntimeError("unavailable")):
            result = self.write(self.a, self.p, "bad")
            self.assertEqual(result["error_code"], "conflict_hold")
            self.assertFalse(result["executed"])
        with patch.object(self.rt.auth, "decide", side_effect=RuntimeError("unavailable")):
            result = self.write(self.a, self.p, "bad")
            self.assertEqual(result["error_code"], "not_authorized")
            self.assertFalse(result["executed"])
        self.rt.set_authorization_level("ask")
        for callback in (lambda _: False, lambda _: {"ok": False}, Mock(side_effect=RuntimeError())):
            self.rt.confirm_callback = callback
            result = self.write(self.a, self.p, "bad", conflict_override=True)
            self.assertFalse(result["ok"])
        self.assertEqual(self.value(self.p), "none")

    def test_one_approval_is_not_shared_or_reused(self):
        self.rt.set_authorization_level("ask")
        self.rt.confirm_callback = lambda _: False
        args = {"page_id": self.p, "control_id": "param:denoise_method",
                "value": "median", "request_id": "approved"}
        with self.rt.approved_tool_call(session_id=self.a.id, task_id=self.a.title,
                                        call_id="call", name="operate_control", args=args):
            for session, params, call_id in ((self.b, args, "call"), (self.a, args, "other"),
                                             (self.a, dict(args, value="wrong"), "call")):
                denied = self.call(session, "operate_control", params, call_id=call_id)
                self.assertFalse(denied["ok"])
            result = self.call(self.a, "operate_control", args, call_id="call")
            self.assertTrue(result["ok"], result)
            self.assertFalse(self.call(self.a, "operate_control", args, call_id="call")["ok"])
        self.assertEqual(self.value(self.p), "median")

    def test_single_measure_approval_is_bound_to_arguments_and_task(self):
        args = {"page_id": self.p, "operation": "stats"}
        self.rt.set_authorization_level("ask")
        with self.rt.approved_tool_call(session_id=self.a.id, task_id="read", call_id="1",
                                        name="measure", args=args):
            for overrides in ({"task_id": "other", "call_id": "1"}, {"task_id": "read", "call_id": "2"}):
                self.assertIsNone(self.rt.prepare_measurement(self.a.id, dict(args), **overrides))
            captured = self.rt.prepare_measurement(self.a.id, dict(args), task_id="read", call_id="1")
            self.assertIsNotNone(captured)
            self.assertIsNone(self.rt.prepare_measurement(self.a.id, dict(args), task_id="read", call_id="1"))
        self.rt.clear_task_artifacts(self.a.id, "read")
        # The kernel loads the plug-in in a private module namespace.
        with self.assertRaisesRegex(Exception, "^task_stopped$") as raised:
            self.rt.prepare_measurement(self.a.id, dict(args), task_id="read", call_id="1")
        self.assertEqual(raised.exception.code, "task_stopped")

    def test_fresh_controller_denies_until_selected_and_explains_revoke(self):
        fresh = self.rt.create_session("fresh", persist=False)
        self.rt.controller(fresh.id)
        args = {"page_id": self.p, "section": "main"}
        denied = self.call(fresh, "inspect_controls", args)
        self.assertEqual(denied.get("reason"), "explicit_target_not_granted", denied)
        self.assertIn("「数据源」中勾选", denied["message"])
        self.assertNotIn(self.p, str(denied))
        self.rt.toggle_source(fresh.id, self.sources[0], True)
        self.assertTrue(self.call(fresh, "inspect_controls", args)["ok"])
        self.rt.toggle_source(fresh.id, self.sources[0], False)
        withdrawn = self.call(fresh, "inspect_controls", args)
        self.assertEqual(withdrawn["reason"], "source_revoked")
        self.assertIn("「数据源」中勾选", withdrawn["message"])
        self.assertNotIn(self.sources[0], str(withdrawn))

    def test_refused_calibration_releases_the_claim_and_source_writer_cannot_be_forked(self):
        args = {"page_id": self.p, "candidate_id": "local-test"}
        tool = "builtin.calibration:request_calibration_commit"
        with patch.object(self.rt, "_run_contribution",
                          return_value={"ok": False, "error_code": "declined", "executed": False}):
            rejected = self.call(self.a, tool, args)
        self.assertEqual(rejected["error_code"], "declined")
        self.assertTrue(self.write(self.b, self.q, "first")["ok"])
        self.assertEqual(self.value(self.q), "first")
        self.rt.clear_task_artifacts(self.b.id, self.b.title)
        with patch.object(self.rt, "_run_contribution", return_value={"ok": True}):
            self.assertTrue(self.call(self.a, tool, args)["ok"])
        before = len(self.ws.list_pages())
        blocked = self.write(self.b, self.q, "blocked", "second", task="second-task")
        self.assertEqual(blocked.get("error_code"), "conflict_hold", blocked)
        self.assertEqual(len(self.ws.list_pages()), before)
        self.assertEqual(self.value(self.q), "first")
        self.rt.clear_task_artifacts(self.a.id, self.a.title)
        self.assertTrue(self.write(self.b, self.q, "after", "second", task="second-task")["ok"])

    def test_copy_is_reused_in_task_and_still_protects_source_after_first_owner_finishes(self):
        self.assertTrue(self.write(self.a, self.p, "first")["ok"])
        copy_id = self.write(self.b, self.q, "second")["page_id"]
        count = len(self.ws.list_pages())
        updated = self.write(self.b, copy_id, "third", "new")
        self.assertTrue(updated["ok"], updated)
        self.assertEqual(updated["page_id"], copy_id)
        self.assertEqual(len(self.ws.list_pages()), count)
        self.assertEqual(self.value(copy_id), "third")
        self.rt.clear_task_artifacts(self.a.id, self.a.title)
        blocked = self.call(self.a, "builtin.calibration:request_calibration_commit",
                            {"source_id": self.sources[0], "candidate_id": "local-test"}, task="other")
        self.assertEqual(blocked.get("error_code"), "conflict_hold", blocked)

    def test_reentrant_revocation_or_task_end_during_copy_discards_the_unwritten_copy(self):
        self.assertTrue(self.write(self.a, self.p, "first")["ok"])
        before = {p.page_id for p in self.ws.list_pages()}
        for transition in ("revoke", "regrant", "end", "restart"):
            with self.subTest(transition=transition):
                self.rt.toggle_source(self.b.id, self.sources[0], True)
                self.rt.start_conflict_task(self.b.id, transition)

                def interrupt(*args, **kwargs):
                    receipt = self.ws.duplicate_page(*args, **kwargs)
                    if transition in ("revoke", "regrant"):
                        self.rt.toggle_source(self.b.id, self.sources[0], False)
                        if transition == "regrant":
                            self.rt.toggle_source(self.b.id, self.sources[0], True)
                    else:
                        self.rt.clear_task_artifacts(self.b.id, transition)
                        self.rt.start_conflict_task(self.b.id, transition if transition == "restart" else "next")
                    return receipt

                proxy = Mock(wraps=self.ws)
                proxy.duplicate_page.side_effect = interrupt
                with patch.object(self.rt, "workspace", proxy):
                    blocked = self.write(self.b, self.q, "second", transition, task=transition)
                self.assertFalse(blocked["ok"])
                self.assertIn(blocked["error_code"], ("task_stopped", "not_authorized"))
                proxy.update_page_params.assert_not_called()
                self.assertEqual({p.page_id for p in self.ws.list_pages()}, before)
                self.assertEqual(self.value(self.q), "none")
                if transition == "revoke":
                    self.assertEqual(self.rt.selected_sources(self.b.id), [])
                self.assertEqual(self.b.target["page_id"], self.q)

    def test_control_id_normalization_and_late_write_of_unclassified_action(self):
        self.assertTrue(self.write(self.a, self.p, "first")["ok"])
        result = self.call(self.b, "operate_control", {
            "control_id": " param:denoise_method ", "page_id": self.p,
            "value": "second", "request_id": "space",
        })
        self.assertTrue(result.get("forked_page"), result)
        self.assertEqual(self.value(self.p), "first")
        self.assertEqual(self.value(result["page_id"]), "second")
        self.rt.clear_task_artifacts(self.b.id, self.b.title)
        self.rt.start_conflict_task(self.b.id, "next")
        count = len(self.ws.list_pages())
        late = self.call(self.b, "operate_control", {
            "control_id": "action:duplicate", "page_id": self.q, "value": "click", "request_id": "late",
        })
        self.assertEqual(late["error_code"], "task_stopped")
        self.assertFalse(late["executed"])
        self.assertEqual(len(self.ws.list_pages()), count)

    def test_unbound_authoring_task_can_only_create_a_new_manifest_or_read_references(self):
        pid = "lab_new"
        project = self.rt.create_session("project", work_mode="authoring", persist=False)
        content = json.dumps({"manifest_version": 2, "api_version": "2.0", "requires_app": ">=2.3.0,<3.0.0",
                              "name": "new", "id": pid, "entry_point": "entry:Plugin", "version": "0.1.0"})
        create = dict(project_id=pid, path="plugin.json", baseline="", content=content, request_id="manifest")
        created = self.call(project, "write_project_file", create)
        self.assertTrue(created.get("ok"), created)
        self.assertEqual(project.project_id, pid)
        write = dict(project_id=pid, path="data.txt", content="keep", request_id="new",
                     baseline=created["project_digest"])
        saved = self.call(project, "write_project_file", write)
        self.assertTrue(saved.get("ok"), saved)
        self.rt.clear_task_artifacts(project.id, project.title)
        ctrl = self.rt.controller(project.id)
        ctrl.set_project("")
        self.assertFalse(project.project_id)
        read = self.rt.execute_tool("read_project_file", dict(project_id=pid, path="data.txt"),
                                    session_id=project.id)
        self.assertEqual(read["content"], "keep")
        for name, args in (
            ("write_project_file", dict(create, request_id="existing")),
            ("write_project_file", dict(write, baseline=saved["file_digest"], request_id="overwrite")),
            ("delete_project_file", dict(project_id=pid, path="data.txt", baseline=saved["file_digest"],
                                         request_id="delete")),
        ):
            result = self.rt.execute_tool(name, args, session_id=project.id)
            self.assertEqual(result.get("reason"), "project_not_bound", result)
            self.assertFalse(result["executed"])
        self.assertEqual(self.rt.projects.store.digest(pid), saved["project_digest"])
        legacy = self.rt.create_session("direct", persist=False)
        direct = self.rt.execute_tool("write_project_file", dict(write, path="legacy.txt",
                                      baseline=saved["project_digest"], request_id="legacy"), session_id=legacy.id)
        self.assertTrue(direct.get("ok"), direct)

    def test_rename_uses_the_actual_target_and_rejects_disagreeing_views(self):
        self.rt.set_session_target(self.b.id, self.sources[0], self.p)
        for session in (self.a, self.b):
            self.rt.start_conflict_task(session.id, session.title)
        before = self.ws.get_page(self.p).title
        view = next(v.view_id for v in self.ws.list_views() if v.page_id == self.q)
        args = dict(action="rename", title="branch", request_id="name")
        stale = self.call(self.b, "manage_view", dict(args, view_id=view))
        self.assertEqual(stale["error_code"], "stale_target")
        self.assertEqual(self.ws.get_page(self.p).title, before)
        isolated = self.call(self.b, "manage_view", dict(args, source_id=self.sources[0]))
        self.assertTrue(isolated.get("forked_page"), isolated)
        self.assertEqual(self.ws.get_page(isolated["page_id"]).title, "branch")
        self.assertEqual(self.ws.get_page(self.p).title, before)
        self.assertEqual(self.a.target["page_id"], self.p)
        self.assertEqual(self.b.target["page_id"], isolated["page_id"])
        blocked = self.call(self.a, "manage_view", dict(
            action="delete_page", page_id=isolated["page_id"], request_id="remove"))
        self.assertEqual(blocked["error_code"], "conflict_hold")
        self.assertEqual(self.ws.get_page(isolated["page_id"]).title, "branch")
        own = self.call(self.a, "manage_view", dict(args, page_id=self.p, title="mine"))
        self.assertTrue(own["ok"], own)
        self.assertFalse(own.get("forked_page"))
        self.assertEqual(self.ws.get_page(self.p).title, "mine")

    def test_delete_checks_source_and_descendants_but_not_an_unrelated_sibling(self):
        parent = self.ws.duplicate_page(self.q, open_view=False, activate=False).page_id
        child = self.ws.create_page("builtin:home", source_id=self.sources[0], parent_page_id=parent,
                                    open_view=False, activate=False).page_id
        self.rt.set_session_target(self.a.id, self.sources[0], child)
        self.rt.set_session_target(self.b.id, self.sources[0], parent)
        for session in (self.a, self.b):
            self.rt.start_conflict_task(session.id, session.title)
        delete = dict(action="delete_page", request_id="remove", source_id=self.sources[0])
        blocked = self.call(self.b, "manage_view", delete)
        self.assertEqual(blocked["error_code"], "conflict_hold")
        self.assertFalse(blocked["executed"])
        self.assertIsNotNone(self.ws.get_page(child))
        root = self.call(self.b, "manage_view", dict(delete, page_id=self.p, request_id="root"))
        self.assertEqual(root["error_code"], "conflict_hold")
        self.assertEqual(len(self.ws.list_sources()), 2)
        sibling = self.ws.duplicate_page(self.q, open_view=False, activate=False).page_id
        unrelated = self.call(self.b, "manage_view", dict(delete, page_id=sibling, request_id="sibling"))
        self.assertTrue(unrelated["ok"], unrelated)
        self.assertIsNone(self.ws.get_page(sibling))
        self.assertIsNotNone(self.ws.get_page(child))
        self.rt.clear_task_artifacts(self.a.id, self.a.title)
        allowed = self.call(self.b, "manage_view", delete)
        self.assertTrue(allowed["ok"], allowed)
        self.assertIsNone(self.ws.get_page(parent))
        self.assertIsNone(self.ws.get_page(child))

    def test_duplicate_replay_uses_original_page_and_rejects_target_switch(self):
        args = dict(action="duplicate", request_id="copy", activate=False, open_view=False)
        copied = self.call(self.b, "manage_view", args)
        self.assertTrue(copied.get("ok"), copied)
        count = len(self.ws.list_pages())
        self.assertEqual(self.call(self.b, "manage_view", args)["page_id"], copied["page_id"])
        self.rt.toggle_source(self.b.id, self.sources[1], True)
        self.rt.set_session_target(self.b.id, self.sources[1], self.r)
        self.rt.toggle_source(self.b.id, self.sources[0], False)
        repeat = self.call(self.b, "manage_view", args)
        self.assertFalse(repeat["ok"])
        self.assertNotIn(copied["page_id"], str(repeat))
        self.assertNotIn(self.sources[0], str(repeat))
        self.assertEqual(len(self.ws.list_pages()), count)

    def test_describe_recovers_only_compatible_single_snapshot_for_extension_models(self):
        from dataclasses import replace

        from bandscope.contracts.data import DataKind, Map2D

        original = self.rt.data.capture_view_data(page_id=self.p, scope="displayed_current")
        render = Map2D(original.array[..., 0], original.axes[0], original.axes[1])
        foreign = replace(original, page_id=self.r, source_id=self.sources[1])
        malformed = replace(original, kind=DataKind.CURVE_1D)
        canvas = Mock(wraps=self.rt.canvas)
        canvas.capture_view_snapshot.return_value = foreign
        data = Mock(wraps=self.rt.data)
        data.capture_view_data.side_effect = lambda **kw: original if kw.get("page_id") == self.p else malformed
        with patch.object(self.rt, "canvas", canvas), patch.object(self.rt, "data", data), \
                patch.object(self.rt, "_provider_snapshot", return_value=render):
            recovered = self.call(self.a, "describe_page", {"page_id": self.p})
        self.assertTrue(recovered["ok"], recovered)
        self.assertTrue(recovered["snapshot"]["available"])
        self.assertEqual(recovered["snapshot"]["shape"], list(original.array.shape))
        self.assertEqual(recovered["snapshot"]["source_id"], self.sources[0])
        data.capture_view_data.assert_any_call(page_id=self.p, scope="displayed_current")
        data.capture_view_data.side_effect = None
        data.capture_view_data.return_value = foreign
        for page_id in (self.p, self.ws.duplicate_page(self.p, open_view=False, activate=False).page_id):
            with patch.object(self.rt, "canvas", canvas), patch.object(self.rt, "data", data), \
                    patch.object(self.rt, "_provider_snapshot", return_value={"curves": [render]}):
                described = self.call(self.a, "describe_page", {"page_id": page_id})
            self.assertTrue(described["ok"], described)
            expected = {"available": False}
            if page_id == self.p:
                expected["view_id"] = self.rt._page_views(page_id)[0].view_id
            self.assertEqual(described["snapshot"], expected)
            self.assertNotIn(self.sources[1], str(described))

    def test_dot_and_colon_ids_cover_the_same_resource(self):
        for family in ("calibration", "denoise", "local_enhancement", "crop_selection", "display_controls"):
            with self.subTest(family=family):
                for separator in (":", "."):
                    self.assertEqual(runtime_conflicts.family("builtin." + family + separator + "write"),
                                     "builtin." + family)
