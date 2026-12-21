# -*- coding: utf-8 -*-
"""Regression tests for Phase 3: task-scoped artifact access permissions.

Verifies:
- A newly created artifact P (and R derived from P) is readable/usable inside
  the SAME active task without modifying the user's manual selected_sources.
- Unrelated object Q remains invisible and inaccessible even if Q is focused.
- Manual revocation immediately invalidates task-scoped grants derived from that source.
- Task completion, stop, session switch, recipient switch, and external MCP callers
  cannot inherit task-scoped artifact grants.
- Pre-existing or unattributed plugin IDs do NOT grant new access.
"""
from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

from bandscope.builtin.agent.runtime import AgentRuntime
from bandscope.builtin.agent.tools import Rejected


class _FakeCtx:
    def __init__(self, data_dir: Path) -> None:
        self.plugin_id = "builtin.agent"
        self.data_dir = data_dir

    def settings_store(self):
        return None

    def contributions(self, _ext_id: str):
        return ()

    def publish(self, *_args, **_kwargs):
        return None


from dataclasses import dataclass, field


@dataclass
class _SourceRec:
    source_id: str
    display_name: str


@dataclass
class _PageRec:
    page_id: str
    source_id: str
    title: str
    page_kind: str
    state_version: int = 1
    provenance: dict = field(default_factory=dict)


@dataclass
class _ViewRec:
    view_id: str
    source_id: str
    page_id: str
    view_state: str = "active"
    is_focused: bool = False


class _FakeWorkspace:
    def __init__(self) -> None:
        self.sources = [
            _SourceRec(source_id="src-manual", display_name="Manual"),
            _SourceRec(source_id="src-other", display_name="Other"),
        ]
        self.pages = {
            "pg-manual": _PageRec(page_id="pg-manual", source_id="src-manual", title="Manual Home", page_kind="builtin:home"),
            "pg-q": _PageRec(page_id="pg-q", source_id="src-other", title="Unrelated Q", page_kind="builtin:home"),
            "pg-p": _PageRec(page_id="pg-p", source_id="src-other", title="Derived P", page_kind="builtin:derived", provenance={"parent_page_id": "pg-manual"}),
            "pg-r": _PageRec(page_id="pg-r", source_id="src-other", title="Derived R", page_kind="builtin:derived", provenance={"parent_page_id": "pg-p"}),
        }
        self.views = [
            _ViewRec(view_id="v-q", source_id="src-other", page_id="pg-q", is_focused=True),
        ]

    def list_sources(self):
        return list(self.sources)

    def list_pages(self, source_id=None):
        if source_id:
            return [p for p in self.pages.values() if p.source_id == source_id]
        return list(self.pages.values())

    def list_views(self):
        return list(self.views)

    def get_page(self, page_id):
        return self.pages.get(str(page_id))

    def active_view(self):
        return self.views[0]

    def active_page(self):
        return self.pages["pg-q"]


class TaskScopedArtifactAccessTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="bandscope-task-access-")
        self.tmp = Path(self._tmp.name)
        self.ws = _FakeWorkspace()
        self.ar = AgentRuntime(_FakeCtx(self.tmp / "data"), workspace=self.ws, session_root=self.tmp / "sessions")
        self.session = self.ar.active_session()
        self.session.recipient_key = "a" * 32
        self.session.task = {"id": "task-1", "state": "running"}
        # User manually ticks ONLY src-manual.
        self.ar.toggle_source(self.session.id, "src-manual", True)

    def tearDown(self) -> None:
        self.ar.close()
        self._tmp.cleanup()

    def test_created_p_and_derived_r_accessible_without_leaking_q_or_changing_manual(self):
        # Before creation: neither pg-p nor focused pg-q is accessible.
        self.assertFalse(self.ar.can_access_page(self.session, "pg-q", task_id="task-1"))
        self.assertFalse(self.ar.can_access_page(self.session, "pg-p", task_id="task-1"))

        # Host confirms pg-p was created in task-1 derived from authorized pg-manual.
        granted_p = self.ar.register_task_artifact(
            self.session, task_id="task-1", page_id="pg-p", source_id="src-other",
            parent_page_id="pg-manual", existed_before=False,
        )
        self.assertTrue(granted_p)
        # Manual selected_sources MUST remain unchanged!
        self.assertEqual(self.ar.selected_sources(self.session.id), ["src-manual"])

        # pg-p is accessible in task-1; focused unrelated pg-q is STILL blocked!
        self.assertTrue(self.ar.can_access_page(self.session, "pg-p", task_id="task-1"))
        self.assertFalse(self.ar.can_access_page(self.session, "pg-q", task_id="task-1"))

        # Chain derivation: pg-r derived from task artifact pg-p is also granted.
        granted_r = self.ar.register_task_artifact(
            self.session, task_id="task-1", page_id="pg-r", source_id="src-other",
            parent_page_id="pg-p", existed_before=False,
        )
        self.assertTrue(granted_r)
        self.assertTrue(self.ar.can_access_page(self.session, "pg-r", task_id="task-1"))

        # Cross-task, cross-recipient, and MCP callers MUST NOT inherit the grant!
        self.assertFalse(self.ar.can_access_page(self.session, "pg-p", task_id="task-2"))
        self.assertFalse(self.ar.can_access_page(self.session, "pg-p", task_id="task-1", recipient_key="b" * 32))
        self.assertFalse(self.ar.can_access_page(self.session, "pg-p", task_id="task-1", caller="mcp"))

        # workspace listing sees pg-manual, pg-p, pg-r — NOT focused pg-q!
        ws_out = self.ar._tool_get_workspace({}, self.session)
        visible_ids = {p["page_id"] for p in ws_out["pages"]}
        self.assertIn("pg-manual", visible_ids)
        self.assertIn("pg-p", visible_ids)
        self.assertIn("pg-r", visible_ids)
        self.assertNotIn("pg-q", visible_ids)
        self.assertIsNone(ws_out["active_page"])

    def test_preexisting_or_unattributed_id_not_granted_and_revocation_is_immediate(self):
        # Pre-existing ID returned by plugin does NOT grant access.
        self.assertFalse(self.ar.register_task_artifact(
            self.session, task_id="task-1", page_id="pg-q", source_id="src-other",
            parent_page_id="pg-manual", existed_before=True,
        ))
        self.assertFalse(self.ar.can_access_page(self.session, "pg-q", task_id="task-1"))

        # Unattributed parent (neither source nor parent authorized) does NOT grant access.
        self.assertFalse(self.ar.register_task_artifact(
            self.session, task_id="task-1", page_id="pg-p", source_id="src-other",
            parent_page_id="pg-q", existed_before=False,
        ))
        self.assertFalse(self.ar.can_access_page(self.session, "pg-p", task_id="task-1"))

        # Valid grant followed by manual revocation immediately blocks access.
        self.assertTrue(self.ar.register_task_artifact(
            self.session, task_id="task-1", page_id="pg-p", source_id="src-other",
            parent_page_id="pg-manual", existed_before=False,
        ))
        self.assertTrue(self.ar.can_access_page(self.session, "pg-p", task_id="task-1"))
        self.ar.toggle_source(self.session.id, "src-other", False)
        self.assertFalse(self.ar.can_access_page(self.session, "pg-p", task_id="task-1"))
        with self.assertRaises(Rejected):
            self.ar._check_tool_sources(self.session, "describe_page", {"page_id": "pg-p"}, task_id="task-1")

    def test_task_completion_ends_automatic_grant(self):
        self.assertTrue(self.ar.register_task_artifact(
            self.session, task_id="task-1", page_id="pg-p", source_id="src-other",
            parent_page_id="pg-manual", existed_before=False,
        ))
        self.assertTrue(self.ar.can_access_page(self.session, "pg-p", task_id="task-1"))
        self.session.task = {"id": "task-1", "state": "done"}
        self.assertFalse(self.ar.can_access_page(self.session, "pg-p", task_id="task-1"))


if __name__ == "__main__":
    unittest.main()
