"""Window-level scheduler for per-session Agent task controllers.

The host owns the resources shared by every conversation in one window: the agent
configuration, the session / Skill stores, the shared ProjectHost, the local MCP
bridge and its pairing table, and the optional background JobRunner (3B hook).
Each conversation gets its own TaskController with independent transport, clock,
grant, memory, cards, task record, request thread and paired MCP grants.

This module does not import Qt; the dialog wires its bridge in through
`ensure_bridge()` and forwards its own listener through `listener`.
"""
from __future__ import annotations

import time

from bandscope.agent import policy
from bandscope.agent.sessions import SessionStore
from bandscope.app.agent_conflicts import ConflictCoordinator
from bandscope.app.agent_task_controller import TaskController

try:  # 3B hook: present only once the background job runner has been added.
    from bandscope.app.agent_jobs import JobRunner as _JobRunner
except Exception:  # pragma: no cover - older checkouts without the runner
    _JobRunner = None

_UNSET = object()


class AgentSessionHost:
    """Owns one TaskController per working session and the shared window services."""

    def __init__(self, window, config, *, store=None, skill_store=None, listener=None,
                 transport_factory=None, clock_factory=None, project_host=None,
                 bridge=None, jobs=_UNSET, conflicts=None):
        self.window = window
        self.config = config
        # One window-level conflict coordinator shared by every session controller.
        self.conflicts = conflicts if conflicts is not None else ConflictCoordinator()
        self.store = store if store is not None else getattr(config, "sessions", None) or SessionStore()
        if skill_store is None:
            skill_store = getattr(config, "skill_store", None) or getattr(window, "skill_store", None)
        self.skill_store = skill_store
        self.listener = listener
        self.transport_factory = transport_factory
        self.clock_factory = clock_factory
        self._controllers = {}
        self._drafts = {}
        self._summaries = {}
        self.mcp_pairs = {}
        self._closed = False
        self._shared_closed = False
        self.viewed_session_id = None
        self._project_host = project_host
        self._project_host_resolved = project_host is not None
        self.policy = getattr(config, "policy", policy.DEFAULT_LEVEL)
        if self.policy not in policy.LEVELS:
            self.policy = policy.DEFAULT_LEVEL
        if jobs is _UNSET:
            self.jobs = _JobRunner() if _JobRunner is not None else None
        else:
            self.jobs = jobs
        self.bridge = bridge
        self._bridge_pair = None
        self._bridge_report = None
        changed = getattr(config, "changed", None)
        self._changed = changed
        if changed is not None and callable(getattr(changed, "connect", None)):
            try:
                changed.connect(self.notify_config_changed)
            except Exception:
                pass

    # ------------------------------------------------------------ shared services

    def _resolve_project_host(self):
        if self._project_host_resolved:
            return self._project_host
        self._project_host_resolved = True
        try:
            attached = getattr(self.window, "project_host", None)
        except Exception:
            attached = None
        if attached is not None:
            self._project_host = attached
            return attached
        try:
            from bandscope.app.agent_projects import ProjectHost
            self._project_host = ProjectHost(self.window)
        except Exception:
            self._project_host = None
        return self._project_host

    @property
    def project_host(self):
        return self._resolve_project_host()

    @property
    def closed(self):
        return self._closed

    def ensure_bridge(self, owner=None, *, pair=None, report=None):
        """Create (or adopt) the single local MCP bridge this window shares."""
        self._bridge_pair = pair
        self._bridge_report = report
        if self.bridge is None:
            from bandscope.app.mcp_bridge import WindowBridge
            self.bridge = WindowBridge(owner if owner is not None else self.window,
                                       self._bridge_pair_call, self._bridge_report_call)
        else:
            if pair is not None:
                try:
                    self.bridge.pair = pair
                except Exception:
                    pass
            if report is not None:
                try:
                    self.bridge.report = report
                except Exception:
                    pass
        return self.bridge

    def _bridge_pair_call(self, client):
        if callable(self._bridge_pair):
            return self._bridge_pair(client)
        return None

    def _bridge_report_call(self, name, args, data):
        if callable(self._bridge_report):
            self._bridge_report(name, args, data)

    def pair_mcp(self, session_id, client=""):
        if self._closed:
            return None
        controller = self.controller_for(session_id)
        if controller is None:
            return None
        hook = getattr(controller, "pair_mcp", None) or getattr(controller, "mcp_grant", None)
        if not callable(hook):
            return None
        grant = hook(client)
        if grant is not None:
            sid = getattr(controller, "bound_session_id", None) or self._controller_session(controller, session_id)
            self.mcp_pairs.setdefault(str(sid or ""), []).append(grant)
        return grant

    mcp_grant = pair_mcp

    def mcp_pairs_for(self, session_id):
        return list(self.mcp_pairs.get(str(session_id or ""), ()))

    # ------------------------------------------------------------- controllers

    def _controller_session(self, controller, fallback=None):
        bound = getattr(controller, "bound_session_id", None)
        if bound:
            return bound
        session = getattr(controller, "session", None)
        if session is not None and getattr(session, "id", None):
            return session.id
        try:
            snap = controller.snapshot()
        except Exception:
            snap = None
        if isinstance(snap, dict) and snap.get("session_id"):
            return str(snap.get("session_id"))
        return fallback

    def _listener_for(self, session_id):
        def listener(event):
            self._forward_event(session_id, event)
        return listener

    def _new_controller(self, session_id):
        clock = None
        transport = None
        if callable(self.clock_factory):
            try:
                clock = self.clock_factory(session_id)
            except TypeError:
                clock = self.clock_factory()
        if callable(self.transport_factory):
            try:
                transport = self.transport_factory(session_id)
            except TypeError:
                transport = self.transport_factory()
        controller = TaskController(self.window, self.config, store=self.store,
                                    listener=self._listener_for(session_id),
                                    clock=clock, transport=transport, managed=True)
        controller.conflicts = self.conflicts
        controller.jobs = self.jobs
        project_host = self._resolve_project_host()
        if project_host is not None:
            controller.project_host = project_host
        if self.skill_store is not None:
            controller._skill_store = self.skill_store
        if getattr(controller, "policy", None) != self.policy:
            controller.policy = self.policy
        if not controller.select_session(session_id):
            controller.select_session(None)
        bound = self._controller_session(controller, session_id)
        if bound:
            self.conflicts.register_session(bound)
        try:
            controller.set_viewed(self.viewed_session_id is None
                                  or str(bound) == str(self.viewed_session_id))
        except Exception:
            pass
        return controller, bound

    def controller_for(self, session_id):
        """Lazily create (or return) the single controller bound to one session."""
        if self._closed:
            return None
        key = session_id if isinstance(session_id, str) and session_id else None
        if key is not None:
            existing = self._controllers.get(key)
            if existing is not None and not getattr(existing, "closed", False):
                try:
                    existing.set_viewed(self.viewed_session_id is None
                                        or str(key) == str(self.viewed_session_id))
                except Exception:
                    pass
                return existing
            self._controllers.pop(key, None)
        controller, bound = self._new_controller(key)
        if bound:
            existing = self._controllers.get(bound)
            if existing is not None and existing is not controller and not getattr(existing, "closed", False):
                try:
                    controller.close()
                except Exception:
                    pass
                return existing
            self._controllers[bound] = controller
        return controller

    def peek_controller(self, session_id):
        return self._controllers.get(str(session_id or ""))

    def controllers(self):
        return [controller for controller in self._controllers.values()
                if not getattr(controller, "closed", False)]

    def session_ids(self):
        return list(self._controllers)

    def _drop_conflict_overlay(self, session_id):
        sid = str(session_id or "")
        if not sid:
            return
        claims = getattr(self.conflicts, "_bandscope_forced_data_claims", None)
        if isinstance(claims, dict):
            for key in [key for key in list(claims) if key and key[0] == sid]:
                claims.pop(key, None)
        owners = getattr(self.conflicts, "_bandscope_trial_owners", None)
        if isinstance(owners, dict):
            for key in [key for key, value in list(owners.items())
                        if isinstance(value, dict) and value.get("session_id") == sid]:
                owners.pop(key, None)

    def _close_one(self, session_id):
        sid = str(session_id or "")
        controller = self._controllers.pop(sid, None)
        closed = False
        bound = sid
        if controller is not None:
            try:
                bound = self._controller_session(controller, sid) or sid
            except Exception:
                bound = sid
            try:
                controller.close()
                closed = True
            except Exception:
                pass
        try:
            self.conflicts.release_session(sid)
            if bound and bound != sid:
                self.conflicts.release_session(bound)
        except Exception:
            pass
        self._drop_conflict_overlay(sid)
        if bound and bound != sid:
            self._drop_conflict_overlay(bound)
        grants = self.mcp_pairs.pop(sid, [])
        for grant in grants or ():
            try:
                if getattr(grant, "active", True):
                    grant.revoke()
            except Exception:
                pass
        if self.jobs is not None:
            cancel = getattr(self.jobs, "cancel_session", None)
            if callable(cancel):
                try:
                    cancel(sid)
                except Exception:
                    pass
        return closed or bool(grants)

    def close_session(self, session_id):
        """Close one session only: save, cancel and revoke its own resources."""
        if not isinstance(session_id, str) or not session_id:
            return False
        return self._close_one(session_id)

    def close(self):
        """Window shutdown: close every session, then shared services exactly once."""
        if self._closed:
            return True
        self._closed = True
        for sid in list(self._controllers):
            self._close_one(sid)
        for sid in list(self.mcp_pairs):
            for grant in self.mcp_pairs.pop(sid, []) or ():
                try:
                    if getattr(grant, "active", True):
                        grant.revoke()
                except Exception:
                    pass
        if self.jobs is not None:
            close_jobs = getattr(self.jobs, "close", None)
            if callable(close_jobs):
                try:
                    close_jobs()
                except Exception:
                    pass
        if not self._shared_closed:
            self._shared_closed = True
            host = self.project_host
            if host is not None and callable(getattr(host, "shutdown", None)):
                try:
                    host.shutdown()
                except Exception:
                    pass
            if self.bridge is not None:
                try:
                    self.bridge.stop()
                except Exception:
                    pass
        changed = self._changed
        if changed is not None and callable(getattr(changed, "disconnect", None)):
            try:
                changed.disconnect(self.notify_config_changed)
            except Exception:
                pass
        return True

    # -------------------------------------------------------------- scheduling

    def tick(self):
        if self._closed:
            return
        for controller in list(self._controllers.values()):
            if getattr(controller, "closed", False):
                continue
            controller.tick()

    # ------------------------------------------------------- events and summaries

    def _summary(self, session_id):
        return self._summaries.setdefault(str(session_id), {
            "session_id": str(session_id), "unread": False, "state": None,
            "running": False, "pending_cards": [], "title": "", "updated": 0.0,
            "last_type": "",
        })

    def _record_summary(self, session_id, event):
        summary = self._summary(session_id)
        kind = str(event.get("type") or "")
        summary["updated"] = time.time()
        summary["last_type"] = kind
        meaningful = False
        if kind == "state":
            snapshot = event.get("snapshot") if isinstance(event.get("snapshot"), dict) else {}
            previous = summary.get("state")
            summary["state"] = snapshot.get("state")
            summary["running"] = bool(snapshot.get("running"))
            summary["pending_cards"] = list(snapshot.get("pending_cards") or [])
            if isinstance(snapshot.get("title"), str):
                summary["title"] = snapshot.get("title")
            meaningful = summary.get("state") != previous
        elif kind in ("entry", "card", "notice"):
            meaningful = True
        if meaningful and str(session_id) != (self.viewed_session_id or ""):
            summary["unread"] = True

    def _forward_event(self, session_hint, event):
        if not isinstance(event, dict):
            return
        event = dict(event)
        sid = str(event.get("session_id") or session_hint or "")
        if sid:
            event["session_id"] = sid
            self._record_summary(sid, event)
        event.setdefault("task_id", "")
        event.setdefault("batch_id", "")
        listener = self.listener
        if callable(listener):
            listener(event)

    def set_viewed_session(self, session_id):
        self.viewed_session_id = session_id if isinstance(session_id, str) and session_id else None
        if self.viewed_session_id:
            summary = self._summary(self.viewed_session_id)
            summary["unread"] = False
        for sid, controller in list(self._controllers.items()):
            if controller is None or getattr(controller, "closed", False):
                continue
            try:
                controller.set_viewed(self.viewed_session_id is None
                                      or str(sid) == str(self.viewed_session_id))
            except Exception:
                pass
        return self.viewed_session_id

    def mark_unread(self, session_id):
        if session_id:
            self._summary(session_id)["unread"] = True

    def clear_unread(self, session_id):
        if session_id:
            self._summary(session_id)["unread"] = False

    def session_summary(self, session_id):
        summary = self._summaries.get(str(session_id))
        if summary is None:
            return None
        copy = dict(summary)
        copy["pending_cards"] = list(summary.get("pending_cards") or [])
        return copy

    def unread_sessions(self):
        return [sid for sid, summary in self._summaries.items() if summary.get("unread")]

    # --------------------------------------------------------------- drafts

    def draft_for(self, session_id):
        key = str(session_id or "")
        return self._drafts.get(key, "")

    def set_draft(self, session_id, text):
        if not session_id:
            return
        self._drafts[str(session_id)] = "" if text is None else str(text)

    # --------------------------------------------------- window-level settings

    def set_policy(self, level):
        if level not in policy.LEVELS:
            raise ValueError("Unknown permission level")
        self.policy = level
        for controller in list(self._controllers.values()):
            if getattr(controller, "closed", False):
                continue
            try:
                controller.set_policy(level)
            except Exception:
                pass
        return True

    def notify_config_changed(self):
        """Re-check every running controller after a window-level setting changes."""
        if self._closed:
            return
        config_policy = getattr(self.config, "policy", None)
        if config_policy in policy.LEVELS and config_policy != self.policy:
            self.policy = config_policy
        for controller in list(self._controllers.values()):
            if getattr(controller, "closed", False):
                continue
            try:
                if getattr(controller, "policy", None) != self.policy:
                    controller.set_policy(self.policy)
                sync = getattr(controller, "_sync_external_config", None)
                if callable(sync):
                    sync()
            except Exception:
                pass
