"""Execution records for one grant: stable run and step IDs, digests, artifacts, failures.

The host schedules every step, so both entry points (built-in assistant and MCP) write
the same record. A record keeps identifiers, digests and outcome codes only: no arrays,
no source aliases, no directory paths and no credentials. The record is host-side; it
is never sent to a model. No Qt.
"""
from __future__ import annotations

import time
from dataclasses import dataclass

#: Oldest steps are dropped beyond this many; the dedup store is separate and unaffected.
MAX_STEPS = 4096

SUCCEEDED = "succeeded"
REPLAYED = "replayed"
FAILED = "failed"
UNCERTAIN = "uncertain"
NOT_EXECUTED = "not_executed"


@dataclass(frozen=True)
class StepRecord:
    """One host-scheduled step: what was asked, under which grant, and what came out."""

    step_id: str
    tool: str
    tool_version: int
    params_digest: str
    target: tuple = ("", "")
    revision: str = ""
    scopes: tuple = ()
    grant_epoch: int = 0
    status: str = NOT_EXECUTED
    executed: bool | None = False
    artifacts: tuple = ()
    error_code: str = ""
    started: float = 0.0
    ended: float = 0.0

    def as_dict(self) -> dict:
        return {
            "step_id": self.step_id,
            "tool": self.tool,
            "tool_version": self.tool_version,
            "params_digest": self.params_digest,
            "target": list(self.target),
            "revision": self.revision,
            "scopes": list(self.scopes),
            "grant_epoch": self.grant_epoch,
            "status": self.status,
            "executed": self.executed,
            "artifacts": [{"kind": kind, "ref": ref} for kind, ref in self.artifacts],
            "error_code": self.error_code,
            "started": self.started,
            "ended": self.ended,
        }


class RunLog:
    """Append-only record of one run: its goal, the grants in force and every step."""

    def __init__(self, run_id, *, goal="", catalog=""):
        self.run_id = str(run_id)
        self.goal = str(goal or "")[:2000]
        self.catalog = str(catalog or "")
        self.grants = {}
        self.ended = ""
        self.dropped = 0
        self.unrecorded = 0
        self._steps = []
        self._sequence = 0

    def next_step_id(self) -> str:
        """Host-assigned ID for a call that carries no caller-supplied request ID."""
        self._sequence += 1
        return f"{self.run_id}-{self._sequence:04d}"

    def grant(self, epoch, *, sources=(), has_directory=False, mode="", scopes=()) -> None:
        """Snapshot the authorization in force; a step refers to it by epoch."""
        self.grants[int(epoch)] = {
            "sources": [str(value) for value in sources],
            "has_directory": bool(has_directory),
            "mode": str(mode),
            "scopes": sorted(scopes),
        }

    def end(self, reason) -> None:
        self.ended = str(reason)

    def record(self, step: StepRecord) -> None:
        if len(self._steps) >= MAX_STEPS:
            self._steps.pop(0)
            self.dropped += 1
        self._steps.append(step)

    def steps(self, *, step_id=None) -> tuple:
        if step_id is None:
            return tuple(self._steps)
        return tuple(step for step in self._steps if step.step_id == step_id)

    def describe(self) -> dict:
        return {
            "run_id": self.run_id,
            "goal": self.goal,
            "catalog": self.catalog,
            "ended": self.ended,
            "dropped": self.dropped,
            "unrecorded": self.unrecorded,
            "grants": [{"epoch": epoch, **self.grants[epoch]} for epoch in sorted(self.grants)],
            "steps": [step.as_dict() for step in self._steps],
        }


def status_of(ok, executed) -> str:
    """Outcome class of a step from its receipt and whether the host ran it."""
    if ok:
        return SUCCEEDED if executed else REPLAYED
    if executed is None:
        return UNCERTAIN
    return FAILED if executed else NOT_EXECUTED


def now() -> float:
    return time.time()
