# -*- coding: utf-8 -*-
"""统一三档授权接入（查 `bandscope.kernel.policy` 的契约矩阵，不另立规则）。

- `ask`：每次询问；
- `auto` / `always`：首次加载与热重载仍须先通过静态检查 + 离屏自测，且自测内容摘要与
  当前工程一致才免确认；
- `INSTALL` / `REPLACE_CORE_PROVIDER` / `CHOICE`：任何档位都强制界面点击或用户选择，
  模型与插件永远不能自批。
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Dict, Mapping, Optional

from bandscope.contracts.agent import (
    AuthorizationClass,
    AuthorizationDecision,
    AuthorizationLevel,
    SelfTestReport,
    authorization_decision,
    requires_selftest,
)
from bandscope.contracts.errors import (
    ConfirmationRequiredError,
    ErrorCode,
    SelftestFailedError,
    SelftestRequiredError,
)
from bandscope.kernel.policy import (
    AuthorizationPolicy,
    PolicyReceipt,
    SelftestEvidence,
    coerce_level,
    coerce_op_class,
    matrix_snapshot,
)

DEFAULT_LEVEL = AuthorizationLevel.ASK.value


@dataclass
class ProjectGateState:
    """Per-project risk banner / rollback bookkeeping for the current window."""

    plugin_id: str
    version: str = ""
    content_sha256: str = ""
    level: str = DEFAULT_LEVEL
    selftest: Optional[SelftestEvidence] = None
    loaded: bool = False
    rollback_available: bool = False
    rollback_plugin_id: str = ""
    banner: Dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "plugin_id": self.plugin_id,
            "version": self.version,
            "content_sha256": self.content_sha256,
            "level": self.level,
            "loaded": self.loaded,
            "rollback_available": self.rollback_available,
            "banner": dict(self.banner),
        }


class AuthorizationManager:
    """Window-level authorization gate shared by chat tools, MCP and trial loading."""

    def __init__(self, level: Any = DEFAULT_LEVEL, *, settings_store: Any = None) -> None:
        raw = DEFAULT_LEVEL
        if settings_store is not None:
            try:
                stored = settings_store.get("authorization_level", DEFAULT_LEVEL)
                if stored in tuple(item.value for item in AuthorizationLevel):
                    raw = stored
            except Exception:
                raw = DEFAULT_LEVEL
        try:
            self._level = coerce_level(level if level is not None else raw)
        except ValueError:
            self._level = AuthorizationLevel.ASK
        self._settings = settings_store
        self._evidence: Optional[SelftestEvidence] = None
        self._digest: str = ""
        self._gates: Dict[str, ProjectGateState] = {}

    # ------------------------------------------------------------------ 档位
    @property
    def level(self) -> AuthorizationLevel:
        return self._level

    def level_value(self) -> str:
        return self._level.value

    def set_level(self, level: Any) -> AuthorizationLevel:
        coerced = coerce_level(level)
        self._level = coerced
        if self._settings is not None:
            try:
                self._settings.set("authorization_level", coerced.value)
            except Exception:
                pass
        return self._level

    # ------------------------------------------------------------------ 自测证据
    @property
    def evidence(self) -> Optional[SelftestEvidence]:
        return self._evidence

    def record_selftest(self, report: SelfTestReport) -> SelftestEvidence:
        evidence = SelftestEvidence(
            content_sha256=str(report.content_sha256 or ""),
            static_check_passed=bool(report.static_check_passed),
            interaction_passed=bool(report.interaction_passed),
            numeric_passed=bool(report.numeric_passed),
        )
        self._evidence = evidence
        self._digest = str(report.content_sha256 or "")
        gate = self._gates.get(str(report.project_id or ""))
        if gate is not None:
            gate.selftest = evidence
            gate.content_sha256 = self._digest
        return evidence

    def evidence_for(self, project_id: str) -> Optional[SelftestEvidence]:
        gate = self._gates.get(str(project_id or ""))
        if gate is not None and gate.selftest is not None:
            return gate.selftest
        return self._evidence

    # ------------------------------------------------------------------ 裁决
    def policy(self, *, evidence: Optional[SelftestEvidence] = None, content_sha256: str = "") -> AuthorizationPolicy:
        policy = AuthorizationPolicy(self._level)
        if evidence is not None or self._evidence is not None:
            policy.set_selftest(evidence if evidence is not None else self._evidence, content_sha256=content_sha256 or self._digest)
        return policy

    def decide(
        self,
        op_class: Any,
        *,
        level: Any = None,
        evidence: Optional[SelftestEvidence] = None,
        content_sha256: Optional[str] = None,
    ) -> PolicyReceipt:
        cls = coerce_op_class(op_class)
        lvl = coerce_level(level) if level is not None else self._level
        policy = AuthorizationPolicy(lvl)
        if evidence is not None or self._evidence is not None:
            policy.set_selftest(
                evidence if evidence is not None else self._evidence,
                content_sha256=self._digest if content_sha256 is None else str(content_sha256 or ""),
            )
        return policy.decide(cls)

    def decide_project(
        self,
        op_class: Any,
        project_id: str,
        *,
        content_sha256: str,
        report: Optional[SelfTestReport] = None,
        human_confirmed: bool = False,
    ) -> TupleDecision:
        """Decide FIRST_LOAD/RELOAD for a concrete project digest."""
        cls = coerce_op_class(op_class)
        evidence = None
        if report is not None:
            evidence = SelftestEvidence(
                content_sha256=str(report.content_sha256 or ""),
                static_check_passed=bool(report.static_check_passed),
                interaction_passed=bool(report.interaction_passed),
                numeric_passed=bool(report.numeric_passed),
            )
            self.record_selftest(report)
        else:
            evidence = self.evidence_for(project_id)
        policy = AuthorizationPolicy(self._level)
        receipt = policy.decide(cls, selftest=evidence, content_sha256=str(content_sha256 or ""))
        allowed = bool(receipt.allowed)
        if not allowed and human_confirmed and receipt.decision is AuthorizationDecision.ASK and not receipt.selftest_required:
            allowed = True
            receipt = PolicyReceipt(
                op_class=receipt.op_class,
                level=receipt.level,
                decision=receipt.decision,
                matrix_decision=receipt.matrix_decision,
                allowed=True,
                code=ErrorCode.OK.value,
                message="已由用户确认。",
                selftest_content_sha256=receipt.selftest_content_sha256,
            )
        return TupleDecision(receipt=receipt, allowed=allowed, evidence=evidence)

    def enforce(
        self,
        op_class: Any,
        *,
        evidence: Optional[SelftestEvidence] = None,
        content_sha256: Optional[str] = None,
        human_confirmed: bool = False,
    ) -> PolicyReceipt:
        cls = coerce_op_class(op_class)
        policy = AuthorizationPolicy(self._level)
        if evidence is not None or self._evidence is not None:
            policy.set_selftest(
                evidence if evidence is not None else self._evidence,
                content_sha256=self._digest if content_sha256 is None else str(content_sha256 or ""),
            )
        return policy.enforce(cls, human_confirmed=human_confirmed)

    # ------------------------------------------------------------------ 风险条与回滚
    def gate_for(self, project_id: str) -> ProjectGateState:
        key = str(project_id or "")
        gate = self._gates.get(key)
        if gate is None:
            gate = ProjectGateState(plugin_id=key, level=self._level.value)
            self._gates[key] = gate
        return gate

    def note_loaded(
        self,
        project_id: str,
        version: str,
        content_sha256: str,
        *,
        rollback_available: bool = True,
        source: str = "trial",
    ) -> Dict[str, Any]:
        gate = self.gate_for(project_id)
        gate.version = str(version or "")
        gate.content_sha256 = str(content_sha256 or "")
        gate.level = self._level.value
        gate.loaded = True
        gate.rollback_available = bool(rollback_available)
        gate.banner = {
            "visible": True,
            "plugin_id": gate.plugin_id,
            "version": gate.version,
            "level": gate.level,
            "content_sha256": gate.content_sha256,
            "rollback_available": gate.rollback_available,
            "message": (
                f"插件 {gate.plugin_id} v{gate.version} 正在当前窗口内试用加载（{source}，授权档位 {gate.level}）。"
                "它运行在主程序进程内；如出现异常会自动回滚，也可以点击「一键回滚」恢复上一版。"
            ),
        }
        return dict(gate.banner)

    def note_failed(self, project_id: str, message: str, *, rolled_back: bool = False) -> Dict[str, Any]:
        gate = self.gate_for(project_id)
        gate.loaded = False
        gate.banner = {
            "visible": True,
            "plugin_id": gate.plugin_id,
            "version": gate.version,
            "level": self._level.value,
            "content_sha256": gate.content_sha256,
            "rollback_available": gate.rollback_available,
            "rolled_back": bool(rolled_back),
            "message": str(message or ""),
        }
        return dict(gate.banner)

    def note_rolled_back(self, project_id: str, message: str = "") -> Dict[str, Any]:
        gate = self.gate_for(project_id)
        gate.banner = {
            "visible": True,
            "plugin_id": gate.plugin_id,
            "version": gate.version,
            "level": self._level.value,
            "content_sha256": gate.content_sha256,
            "rollback_available": False,
            "rolled_back": True,
            "message": message or "已回滚到上一份成功版本。",
        }
        return dict(gate.banner)

    def note_ended(self, project_id: str) -> None:
        gate = self.gate_for(project_id)
        gate.loaded = False
        gate.rollback_available = False
        gate.banner = {"visible": False, "plugin_id": gate.plugin_id}

    def risk_banner(self, project_id: str = "") -> Dict[str, Any]:
        if project_id:
            return dict(self.gate_for(project_id).banner)
        visible = [dict(gate.banner) for gate in self._gates.values() if gate.banner.get("visible")]
        return visible[-1] if visible else {"visible": False}

    def snapshot(self) -> Dict[str, Any]:
        return {
            "level": self._level.value,
            "matrix": matrix_snapshot(),
            "gates": {key: gate.to_dict() for key, gate in self._gates.items()},
        }

    def restore(self, state: Mapping[str, Any]) -> None:
        if not isinstance(state, Mapping):
            return
        level = state.get("level")
        if level in tuple(item.value for item in AuthorizationLevel):
            self._level = coerce_level(level)
        gates = state.get("gates")
        if isinstance(gates, Mapping):
            for key, value in gates.items():
                if isinstance(value, Mapping):
                    self._gates[str(key)] = ProjectGateState(
                        plugin_id=str(value.get("plugin_id") or key),
                        version=str(value.get("version") or ""),
                        content_sha256=str(value.get("content_sha256") or ""),
                        level=str(value.get("level") or self._level.value),
                        loaded=bool(value.get("loaded")),
                        rollback_available=bool(value.get("rollback_available")),
                        banner=dict(value.get("banner") or {}),
                    )


@dataclass(frozen=True)
class TupleDecision:
    receipt: PolicyReceipt
    allowed: bool
    evidence: Optional[SelftestEvidence] = None

    def to_dict(self) -> Dict[str, Any]:
        payload = dict(self.receipt.to_dict())
        payload["allowed"] = bool(self.allowed)
        return payload


__all__ = [
    "AuthorizationManager",
    "AuthorizationClass",
    "AuthorizationDecision",
    "AuthorizationLevel",
    "ProjectGateState",
    "TupleDecision",
    "matrix_snapshot",
    "requires_selftest",
    "authorization_decision",
]
