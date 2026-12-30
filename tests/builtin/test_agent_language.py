"""Synthetic, offline coverage for reply policy and multilingual local controls."""
from __future__ import annotations

import json
import unittest

from bandscope.builtin.agent import card_flow, intent, task_commands
from bandscope.builtin.agent.deepseek import Settings, Turn
from bandscope.builtin.agent.language import reply_language
from bandscope.builtin.agent.task_state import TaskRecord
from bandscope.core import i18n


class AgentLanguageTests(unittest.TestCase):
    def setUp(self):
        self.addCleanup(i18n.set_language, i18n.language_preference())
        i18n.set_language("de")

    def test_explicit_language_question_then_interface(self):
        for question, expected in (
            ("请用德语回答。为什么会有两个峰？", "de"),
            ("请用英文解释费米能级。", "en"),
            ("Explain this in Chinese.", "zh"),
            ("Bitte antworte auf Englisch. Wie breit ist die Linie?", "en"),
            ("Answer in German. What is the intensity?", "de"),
            ("What is the energy of the second peak?", "en"),
            ("Welches Spektrum hat die höchste Intensität?", "de"),
            ("为什么峰位不同？", "zh"),
            ("Explain the label '用中文回答'.", "en"),
            ("EDC 0.5 eV", "de"),
        ):
            with self.subTest(question=question):
                self.assertEqual(reply_language(question), expected)

    def test_reply_language_survives_reconfigure_compaction_and_ui_change(self):
        settings = Settings(key="", endpoint="http://localhost", model="deepseek-flash")
        turn = Turn(settings, {}, "Please answer in German.")
        i18n.set_language("zh")
        turn.reconfigure(turn.instruction, {})
        self.assertEqual(turn.messages[0]["content"].count("本轮建议使用德语"), 1)
        self.assertNotIn("用中文回答", turn.messages[0]["content"])
        requests = []

        def transport(settings, body, timeout, on_delta=None):
            requests.append(body)
            return {"choices": [{"message": {"role": "assistant", "content": "Zusammenfassung."}}]}

        turn._summarize([{"role": "user", "content": "用户原文"}], transport)
        self.assertIn("德语摘要", requests[0]["messages"][0]["content"])
        self.assertEqual(requests[0]["messages"][1]["content"], "用户原文")

    def test_controls_respect_quotes_negations_and_conditions(self):
        active = intent.IntentContext(True)
        paused = intent.IntentContext(True, state="paused")
        for samples, expected in (
                (("暂停", "please pause the task", "Bitte pausieren"), intent.INTENT_PAUSE),
                (("停止任务", "Cancel this task.", "Brich die Aufgabe ab!"), intent.INTENT_STOP),
                (("不要停止", "do not stop", "Bitte nicht stoppen!", "Do not skip the export",
                  "Why did you say “stop”?", "„Stopp“", "Wenn das passiert, bitte abbrechen",
                  "Export nicht abbrechen.", "Should I cancel the job?"), intent.INTENT_NONE)):
            for text in samples:
                with self.subTest(text=text):
                    self.assertEqual(intent.classify(text, active).kind, expected)
        for text in ("继续", "Continue", "Continue the task", "Fortsetzen", "Mach weiter"):
            self.assertTrue(intent.is_resume_command(text), text)
            self.assertEqual(intent.classify(text, paused).kind, intent.INTENT_RESUME)
        for text in ("Yes", "Ja", "确认"):
            self.assertTrue(intent.has_affirmative(text))
            self.assertFalse(card_flow.conflict_option_from_text(text, "pause_ask"))
        for text in ("No", "Nein", "Nicht wechseln", "Don't switch", "不切换"):
            self.assertTrue(intent.is_negative_reply(text))
            self.assertFalse(intent.has_affirmative(text))
        for text in ("don't apply", "why apply anyway?", "„trotzdem anwenden“"):
            self.assertFalse(card_flow.conflict_option_from_text(text, "pause_ask"))

    def test_cancel_step_uses_bound_ids_and_targets_across_languages(self):
        steps = ({"id": "a", "text": "Export A.csv"}, {"id": "b", "text": "B.pdf exportieren"})
        context = intent.IntentContext(True, plan_steps=steps)
        for phrase in ("跳过导出", "Skip export", "Export überspringen"):
            self.assertEqual(intent.classify(phrase, context).kind, intent.INTENT_AMBIGUOUS)
        for phrase in ("跳过步骤 b", "Skip step b", "Schritt b überspringen", "Skip export B.pdf"):
            with self.subTest(phrase=phrase):
                decision = intent.classify(phrase, context)
                self.assertEqual(decision.kind, intent.INTENT_CANCEL_STEP)
                record, = decision.bindings
                self.assertEqual(record["step_id"], "b")
                self.assertEqual(record["action"], "export")
                i18n.set_language("en")
                restored = TaskRecord.from_dict(json.loads(json.dumps(TaskRecord(skipped_steps=[record]).to_dict())))
                restored.skipped_steps[0]["label"] = "Erledigt"
                for tool, args in (
                        ("export_map", {"filename": "B.pdf", "fmt": "pdf"}),
                        ("run_plugin_action", {"tool_id": "builtin.export:export_page",
                                               "params": {"format_id": "pdf", "target_path": "C:/out/B.pdf"}})):
                    self.assertTrue(intent.cancelled_step_for_tool(restored.skipped_steps, tool, args))
                self.assertFalse(intent.cancelled_step_for_tool(restored.skipped_steps, "export_1d",
                                                               {"filename": "A.csv", "fmt": "csv"}))

    def test_independent_cancelled_actions(self):
        decision = intent.classify("Skip denoising and rotation", intent.IntentContext(True))
        for control in ("denoise", "rotation"):
            self.assertTrue(intent.cancelled_step_for_tool(decision.bindings, "operate_control",
                                                          {"control_id": control}))
        self.assertFalse(intent.cancelled_step_for_tool(decision.bindings, "operate_control", {"control": "gamma"}))
        self.assertTrue(task_commands.control("Diesen Schritt überspringen")[0])
        self.assertTrue(intent.cancelled_step_for_tool(["导出"], "export_map", {}))

    def test_export_cancellation_without_a_target_covers_renamed_files(self):
        context = intent.IntentContext(True, plan_steps=({"id": "a", "text": "Export result.csv"},))
        for command in ("跳过导出", "Skip export", "Export überspringen"):
            decision = intent.classify(command, context)
            self.assertTrue(intent.cancelled_step_for_tool(decision.bindings, "export_1d",
                                                           {"filename": "renamed.csv"}))
        target = intent.classify("跳过导出result.csv", context)
        self.assertEqual(target.bindings[0]["filename"], "result.csv")
        self.assertFalse(intent.has_consent("“同意”"))
        self.assertFalse(intent.has_consent("可以？"))
