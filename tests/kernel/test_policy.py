# -*- coding: utf-8 -*-
import unittest

from bandscope.contracts.agent import (
    AuthorizationClass,
    AuthorizationDecision,
    AuthorizationLevel,
    SelfTestReport,
    authorization_decision,
)
from bandscope.contracts.errors import (
    ConfirmationRequiredError,
    ErrorCode,
    SelftestFailedError,
    SelftestRequiredError,
)
from bandscope.kernel.policy import AuthorizationPolicy, SelftestEvidence


EVIDENCE = SelftestEvidence(
    content_sha256="abc123",
    static_check_passed=True,
    interaction_passed=True,
    numeric_passed=True,
)


class AuthorizationPolicyTests(unittest.TestCase):
    def test_matrix_matches_contract_for_all_10_by_3_cells(self):
        for cls in AuthorizationClass:
            for level in AuthorizationLevel:
                policy = AuthorizationPolicy(level)
                receipt = policy.decide(cls, selftest=EVIDENCE, content_sha256="abc123")
                self.assertEqual(receipt.matrix_decision, authorization_decision(cls, level), msg=(cls, level))
                self.assertEqual(receipt.op_class, cls)
                self.assertEqual(receipt.level, level)
                if receipt.matrix_decision is AuthorizationDecision.AUTO_IF_SELFTEST:
                    self.assertTrue(receipt.allowed, msg=(cls, level))
                    self.assertEqual(receipt.decision, AuthorizationDecision.AUTO)
                elif receipt.matrix_decision is AuthorizationDecision.AUTO:
                    self.assertTrue(receipt.allowed, msg=(cls, level))
                    self.assertEqual(receipt.code, ErrorCode.OK.value)
                elif receipt.matrix_decision is AuthorizationDecision.ASK:
                    self.assertFalse(receipt.allowed, msg=(cls, level))
                    self.assertEqual(receipt.decision, AuthorizationDecision.ASK)
                elif receipt.matrix_decision is AuthorizationDecision.REQUIRE_UI_CONFIRM:
                    self.assertFalse(receipt.allowed, msg=(cls, level))
                    self.assertTrue(receipt.requires_ui_confirm)
                    self.assertEqual(receipt.code, ErrorCode.CONFIRMATION_REQUIRED.value)
                elif receipt.matrix_decision is AuthorizationDecision.REQUIRE_USER_CHOICE:
                    self.assertFalse(receipt.allowed, msg=(cls, level))
                    self.assertTrue(receipt.requires_user_choice)
                    self.assertEqual(receipt.code, ErrorCode.CONFIRMATION_REQUIRED.value)

    def test_first_load_and_reload_require_selftest_in_auto_and_always(self):
        for level in (AuthorizationLevel.AUTO, AuthorizationLevel.ALWAYS):
            for cls in (AuthorizationClass.FIRST_LOAD, AuthorizationClass.RELOAD):
                policy = AuthorizationPolicy(level, content_sha256="abc123")
                missing = policy.decide(cls)
                self.assertFalse(missing.allowed, msg=(cls, level))
                self.assertTrue(missing.selftest_required)
                self.assertEqual(missing.code, ErrorCode.SELFTEST_REQUIRED.value)
                self.assertEqual(missing.decision, AuthorizationDecision.ASK)

                stale = policy.decide(cls, content_sha256="changed")
                self.assertFalse(stale.allowed)
                self.assertEqual(stale.code, ErrorCode.SELFTEST_REQUIRED.value)

                failed = SelftestEvidence(content_sha256="abc123", static_check_passed=True, interaction_passed=False)
                bad = policy.decide(cls, selftest=failed, content_sha256="abc123")
                self.assertFalse(bad.allowed)
                self.assertTrue(bad.selftest_required)

                ok = policy.decide(cls, selftest=EVIDENCE, content_sha256="abc123")
                self.assertTrue(ok.allowed)
                self.assertEqual(ok.code, ErrorCode.OK.value)
                self.assertEqual(ok.decision, AuthorizationDecision.AUTO)

    def test_install_replace_core_provider_and_choice_never_auto_approve(self):
        for level in AuthorizationLevel:
            policy = AuthorizationPolicy(level)
            for cls, flag in (
                (AuthorizationClass.INSTALL, "requires_ui_confirm"),
                (AuthorizationClass.REPLACE_CORE_PROVIDER, "requires_ui_confirm"),
                (AuthorizationClass.CHOICE, "requires_user_choice"),
            ):
                receipt = policy.decide(cls, selftest=EVIDENCE, content_sha256="abc123")
                self.assertFalse(receipt.allowed, msg=(cls, level))
                self.assertTrue(getattr(receipt, flag), msg=(cls, level))

    def test_ask_level_requires_user_confirmation(self):
        policy = AuthorizationPolicy(AuthorizationLevel.ASK)
        receipt = policy.decide(AuthorizationClass.READ)
        self.assertFalse(receipt.allowed)
        self.assertEqual(receipt.decision, AuthorizationDecision.ASK)
        self.assertEqual(receipt.code, ErrorCode.CONFIRMATION_REQUIRED.value)

    def test_enforce_raises_contract_exceptions(self):
        policy = AuthorizationPolicy(AuthorizationLevel.AUTO, content_sha256="abc123")
        with self.assertRaises(ConfirmationRequiredError):
            policy.enforce(AuthorizationClass.INSTALL)
        with self.assertRaises(SelftestRequiredError):
            policy.enforce(AuthorizationClass.FIRST_LOAD)
        failed = SelftestEvidence(content_sha256="abc123", static_check_passed=False, interaction_passed=True)
        with self.assertRaises(SelftestFailedError):
            policy.enforce(AuthorizationClass.FIRST_LOAD, selftest=failed, content_sha256="abc123")
        allowed = policy.enforce(AuthorizationClass.FIRST_LOAD, selftest=EVIDENCE, content_sha256="abc123")
        self.assertTrue(allowed.allowed)
        ask = AuthorizationPolicy(AuthorizationLevel.ASK)
        with self.assertRaises(ConfirmationRequiredError):
            ask.enforce(AuthorizationClass.READ)
        self.assertTrue(ask.enforce(AuthorizationClass.READ, human_confirmed=True).allowed)

    def test_selftest_evidence_from_report_binds_content_sha(self):
        report = SelfTestReport(
            project_id="p",
            content_sha256="digest-1",
            numeric_passed=True,
            interaction_passed=True,
            static_check_passed=True,
        )
        evidence = SelftestEvidence.from_report(report)
        self.assertTrue(evidence.passed)
        policy = AuthorizationPolicy(AuthorizationLevel.AUTO)
        self.assertTrue(policy.decide(AuthorizationClass.RELOAD, selftest=evidence, content_sha256="digest-1").allowed)
        policy.set_content_sha256("digest-2")
        self.assertFalse(policy.decide(AuthorizationClass.RELOAD, selftest=evidence).allowed)


if __name__ == "__main__":
    unittest.main()
