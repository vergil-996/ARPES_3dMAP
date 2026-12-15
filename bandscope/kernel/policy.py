# -*- coding: utf-8 -*-
"""统一三档授权裁决引擎（ask / auto / always）。

唯一权威是 ``bandscope.contracts.agent.AUTHORIZATION_MATRIX`` 与
``authorization_decision()``；本模块只查表并叠加两条硬约束：

1. ``INSTALL`` / ``REPLACE_CORE_PROVIDER`` / ``CHOICE`` 在任何档位都必须由用户
   在界面上确认/选择，模型与插件永远不能自批。
2. ``FIRST_LOAD`` / ``RELOAD`` 在 ``auto`` / ``always`` 下的 ``auto_if_selftest``
   必须绑定「静态检查 + 离屏自测通过」且内容 SHA-256 与当前工程一致的证据；
   摘要变化或证据缺失时降级为询问并返回 ``selftest_required``。
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Mapping, Optional, Union

from bandscope.contracts.agent import (
    AUTHORIZATION_MATRIX,
    AuthorizationClass,
    AuthorizationDecision,
    AuthorizationLevel,
    SelfTestReport,
    authorization_decision,
    requires_selftest,
    requires_user_confirmation,
)
from bandscope.contracts.errors import (
    ConfirmationRequiredError,
    ErrorCode,
    NotAuthorizedError,
    SelftestRequiredError,
    SelftestFailedError,
)

#: 唯一允许修改 core_providers 的调用方标识（设置页显式确认路径）。
SETTINGS_UI_ACTOR = "settings_ui"


def coerce_op_class(value: Union[AuthorizationClass, str]) -> AuthorizationClass:
    if isinstance(value, AuthorizationClass):
        return value
    try:
        return AuthorizationClass(str(value).strip().lower())
    except ValueError as exc:
        raise ValueError(f"未知的授权类别：{value!r}") from exc


def coerce_level(value: Union[AuthorizationLevel, str]) -> AuthorizationLevel:
    if isinstance(value, AuthorizationLevel):
        return value
    try:
        return AuthorizationLevel(str(value).strip().lower())
    except ValueError as exc:
        raise ValueError(f"未知的授权档位：{value!r}") from exc


def can_actor_modify_core_providers(actor: Any) -> bool:
    """核心服务提供者只能由设置页显式确认路径修改。"""
    return str(actor or "") == SETTINGS_UI_ACTOR


@dataclass(frozen=True)
class SelftestEvidence:
    """绑定到一次工程内容摘要的离屏自测证据。"""

    content_sha256: str
    static_check_passed: bool = False
    interaction_passed: bool = False
    numeric_passed: bool = True

    @property
    def passed(self) -> bool:
        return bool(self.static_check_passed and self.interaction_passed and self.numeric_passed)

    def matches(self, content_sha256: Optional[str]) -> bool:
        expected = str(self.content_sha256 or "").strip()
        actual = str(content_sha256 or "").strip()
        return bool(expected) and bool(actual) and expected == actual

    @classmethod
    def from_report(cls, report: SelfTestReport) -> "SelftestEvidence":
        return cls(
            content_sha256=str(report.content_sha256 or ""),
            static_check_passed=bool(report.static_check_passed),
            interaction_passed=bool(report.interaction_passed),
            numeric_passed=True,
        )


@dataclass(frozen=True)
class PolicyReceipt:
    """一次授权裁决的完整结果（``to_dict`` 可直接给 Agent/MCP JSON）。"""

    op_class: AuthorizationClass
    level: AuthorizationLevel
    decision: AuthorizationDecision
    matrix_decision: AuthorizationDecision
    allowed: bool
    code: str
    message: str
    requires_ui_confirm: bool = False
    requires_user_choice: bool = False
    selftest_required: bool = False
    selftest_content_sha256: str = ""

    def to_dict(self) -> Mapping[str, Any]:
        return {
            "ok": self.allowed,
            "op_class": self.op_class.value,
            "level": self.level.value,
            "decision": self.decision.value,
            "matrix_decision": self.matrix_decision.value,
            "code": self.code,
            "message": self.message,
            "requires_ui_confirm": self.requires_ui_confirm,
            "requires_user_choice": self.requires_user_choice,
            "selftest_required": self.selftest_required,
            "selftest_content_sha256": self.selftest_content_sha256,
        }


class AuthorizationPolicy:
    """统一授权裁决器：Agent、MCP、Trial 与设置页共用同一份实现。"""

    def __init__(
        self,
        level: Union[AuthorizationLevel, str] = AuthorizationLevel.ASK,
        *,
        selftest: Optional[SelftestEvidence] = None,
        content_sha256: str = "",
    ) -> None:
        self._level = coerce_level(level)
        self._selftest = selftest
        self._content_sha256 = str(content_sha256 or "")

    @property
    def level(self) -> AuthorizationLevel:
        return self._level

    def set_level(self, level: Union[AuthorizationLevel, str]) -> AuthorizationLevel:
        self._level = coerce_level(level)
        return self._level

    @property
    def selftest(self) -> Optional[SelftestEvidence]:
        return self._selftest

    def set_selftest(self, evidence: Optional[SelftestEvidence], *, content_sha256: Optional[str] = None) -> None:
        self._selftest = evidence
        if content_sha256 is not None:
            self._content_sha256 = str(content_sha256 or "")

    def set_content_sha256(self, content_sha256: str) -> None:
        """工程内容变化时更新当前摘要；旧自测证据自然失配。"""
        self._content_sha256 = str(content_sha256 or "")

    def decide(
        self,
        op_class: Union[AuthorizationClass, str],
        *,
        level: Optional[Union[AuthorizationLevel, str]] = None,
        selftest: Optional[SelftestEvidence] = None,
        content_sha256: Optional[str] = None,
    ) -> PolicyReceipt:
        cls = coerce_op_class(op_class)
        lvl = coerce_level(level) if level is not None else self._level
        matrix_decision = authorization_decision(cls, lvl)
        evidence = selftest if selftest is not None else self._selftest
        current_digest = self._content_sha256 if content_sha256 is None else str(content_sha256 or "")
        evidence_digest = evidence.content_sha256 if evidence is not None else ""

        if matrix_decision is AuthorizationDecision.REQUIRE_UI_CONFIRM:
            return PolicyReceipt(
                op_class=cls,
                level=lvl,
                decision=AuthorizationDecision.REQUIRE_UI_CONFIRM,
                matrix_decision=matrix_decision,
                allowed=False,
                code=ErrorCode.CONFIRMATION_REQUIRED.value,
                message="该操作在任何授权档位都必须由用户在界面上显式确认，模型与插件不能自批。",
                requires_ui_confirm=True,
                selftest_content_sha256=evidence_digest,
            )
        if matrix_decision is AuthorizationDecision.REQUIRE_USER_CHOICE:
            return PolicyReceipt(
                op_class=cls,
                level=lvl,
                decision=AuthorizationDecision.REQUIRE_USER_CHOICE,
                matrix_decision=matrix_decision,
                allowed=False,
                code=ErrorCode.CONFIRMATION_REQUIRED.value,
                message="该操作必须由用户本人选择，模型不能替用户拍板。",
                requires_user_choice=True,
                selftest_content_sha256=evidence_digest,
            )
        if matrix_decision is AuthorizationDecision.ASK:
            return PolicyReceipt(
                op_class=cls,
                level=lvl,
                decision=AuthorizationDecision.ASK,
                matrix_decision=matrix_decision,
                allowed=False,
                code=ErrorCode.CONFIRMATION_REQUIRED.value,
                message="当前授权档位要求先询问用户。",
                selftest_content_sha256=evidence_digest,
            )
        if matrix_decision is AuthorizationDecision.AUTO:
            return PolicyReceipt(
                op_class=cls,
                level=lvl,
                decision=AuthorizationDecision.AUTO,
                matrix_decision=matrix_decision,
                allowed=True,
                code=ErrorCode.OK.value,
                message="当前档位允许自动执行。",
                selftest_content_sha256=evidence_digest,
            )
        if matrix_decision is AuthorizationDecision.AUTO_IF_SELFTEST:
            if (
                evidence is not None
                and evidence.passed
                and evidence.matches(current_digest)
                and evidence.matches(evidence_digest)
            ):
                return PolicyReceipt(
                    op_class=cls,
                    level=lvl,
                    decision=AuthorizationDecision.AUTO,
                    matrix_decision=matrix_decision,
                    allowed=True,
                    code=ErrorCode.OK.value,
                    message="静态检查与离屏自测已通过，且内容摘要一致，允许免确认执行。",
                    selftest_content_sha256=evidence_digest,
                )
            if evidence is not None and not evidence.passed:
                message = "离屏自测未通过或静态检查失败，必须先完成并通过自测。"
            elif evidence is not None and not evidence.matches(current_digest):
                message = "工程内容在自测之后发生变化，旧的自测结论已失效，请重新自测。"
            else:
                message = "该操作在 auto/always 档位仍需先通过静态检查与离屏自测。"
            return PolicyReceipt(
                op_class=cls,
                level=lvl,
                decision=AuthorizationDecision.ASK,
                matrix_decision=matrix_decision,
                allowed=False,
                code=ErrorCode.SELFTEST_REQUIRED.value,
                message=message,
                selftest_required=True,
                selftest_content_sha256=evidence_digest,
            )
        raise ValueError(f"未知的裁决类型：{matrix_decision!r}")

    def enforce(
        self,
        op_class: Union[AuthorizationClass, str],
        *,
        level: Optional[Union[AuthorizationLevel, str]] = None,
        selftest: Optional[SelftestEvidence] = None,
        content_sha256: Optional[str] = None,
        human_confirmed: bool = False,
    ) -> PolicyReceipt:
        """在裁决不允许自动执行时抛出对应契约异常。"""
        receipt = self.decide(
            op_class, level=level, selftest=selftest, content_sha256=content_sha256
        )
        if receipt.allowed:
            return receipt
        if receipt.selftest_required:
            if selftest is not None and not selftest.passed and selftest.matches(
                self._content_sha256 if content_sha256 is None else content_sha256
            ):
                raise SelftestFailedError(receipt.message)
            raise SelftestRequiredError(receipt.message)
        if receipt.requires_ui_confirm:
            raise ConfirmationRequiredError(receipt.message)
        if receipt.requires_user_choice:
            raise ConfirmationRequiredError(receipt.message)
        if receipt.decision is AuthorizationDecision.ASK and not human_confirmed:
            raise ConfirmationRequiredError(receipt.message)
        if human_confirmed:
            return PolicyReceipt(
                op_class=receipt.op_class,
                level=receipt.level,
                decision=receipt.decision,
                matrix_decision=receipt.matrix_decision,
                allowed=True,
                code=ErrorCode.OK.value,
                message="已由用户确认。",
                selftest_content_sha256=receipt.selftest_content_sha256,
            )
        raise NotAuthorizedError(receipt.message)


def matrix_snapshot():
    """返回契约矩阵的只读副本（供契约自省与测试核对，不参与裁决）。"""
    return {
        cls.value: {lvl.value: AUTHORIZATION_MATRIX[cls][lvl].value for lvl in AuthorizationLevel}
        for cls in AuthorizationClass
    }
