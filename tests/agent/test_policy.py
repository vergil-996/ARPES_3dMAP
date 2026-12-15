import unittest
from unittest.mock import patch

from bandscope.agent import policy, tools


TABLE = {
    policy.READ: {"ask": "ask", "auto": "auto", "always": "auto"},
    policy.SENSITIVE: {"ask": "ask", "auto": "auto", "always": "auto"},
    policy.EXPORT: {"ask": "ask", "auto": "ask", "always": "auto"},
    policy.CHOICE: {"ask": "user", "auto": "user", "always": "user"},
    policy.ONESHOT: {"ask": "ask", "auto": "auto", "always": "auto"},
    policy.COMMIT: {"ask": "ask", "auto": "auto", "always": "auto"},
    policy.PROJECT_EDIT: {"ask": "ask", "auto": "auto", "always": "auto"},
    policy.PROJECT_CHECK: {"ask": "ask", "auto": "auto", "always": "auto"},
    policy.SYNTHETIC_TEST: {"ask": "ask", "auto": "auto", "always": "auto"},
    policy.FIX_CODE: {"ask": "ask", "auto": "auto", "always": "auto"},
    policy.FIRST_LOAD: {"ask": "ask", "auto": "auto", "always": "auto"},
    policy.RELOAD: {"ask": "ask", "auto": "auto", "always": "auto"},
    policy.INSTALL: {"ask": "click", "auto": "click", "always": "click"},
}


class PolicyTableTests(unittest.TestCase):
    def test_constants(self):
        self.assertEqual((policy.ASK, policy.AUTO, policy.ALWAYS), ("ask", "auto", "always"))
        self.assertEqual(policy.LEVELS, ("ask", "auto", "always"))
        self.assertEqual(policy.DEFAULT_LEVEL, policy.AUTO)
        self.assertEqual(set(policy.OP_CLASSES), set(TABLE))

    def test_every_decision_row(self):
        for op_class, expected in TABLE.items():
            for level in policy.LEVELS:
                with self.subTest(op_class=op_class, level=level):
                    self.assertEqual(policy.decide(level, op_class), expected[level])

    def test_forced_rows(self):
        for op_class in policy.OP_CLASSES:
            self.assertEqual(policy.forced(op_class), op_class in (
                policy.CHOICE, policy.INSTALL))

    def test_unknown_level_or_class_raises(self):
        with self.assertRaises(ValueError):
            policy.decide("sometimes", policy.READ)
        with self.assertRaises(ValueError):
            policy.decide(policy.AUTO, "unknown_op")


class ClassifyTests(unittest.TestCase):
    READ_NAMES = (
        "get_workspace", "describe_page", "measure", "inspect_controls", "task_status",
        "task_stop", "create_result", "run_selection_edc", "list_plugin_actions",
        "describe_plugin_action", "query_plugin_api", "list_projects", "find_project",
        "read_project_file", "diff_project", "check_project",
    )

    def test_read_names(self):
        for name in self.READ_NAMES:
            with self.subTest(name=name):
                self.assertEqual(policy.classify(name, {}), policy.READ)
        self.assertEqual(policy.classify("preview", {}), policy.READ)
        self.assertEqual(policy.classify("preview", {"image": False}), policy.READ)
        self.assertEqual(policy.classify("manage_view", {"action": "open"}), policy.READ)
        self.assertEqual(policy.classify("manage_view", {}), policy.READ)

    def test_sensitive_names(self):
        for name in ("observe_plot", "operate_control", "run_plugin_action"):
            with self.subTest(name=name):
                self.assertEqual(policy.classify(name, {}), policy.SENSITIVE)
        for name in ("export_1d", "export_map"):
            with self.subTest(name=name):
                self.assertEqual(policy.classify(name, {}), policy.EXPORT)
        self.assertEqual(
            policy.classify("run_oneshot_code", {"outputs": [{"name": "v", "kind": "volume3d", "filename": "out.npz"}]}),
            policy.EXPORT,
        )
        self.assertEqual(policy.classify("preview", {"image": True}), policy.SENSITIVE)
        self.assertEqual(policy.classify("manage_view", {"action": "delete_page"}),
                         policy.SENSITIVE)

    def test_choice_and_other_classes(self):
        for name in ("ask_user", "present_plan", "update_goal", "propose_skill"):
            self.assertEqual(policy.classify(name, {}), policy.CHOICE)
        self.assertEqual(policy.classify("run_oneshot_code", {}), policy.ONESHOT)
        self.assertEqual(policy.classify("commit_result", {}), policy.COMMIT)
        self.assertEqual(policy.classify("write_project_file", {"path": "a.py"}),
                         policy.PROJECT_EDIT)
        self.assertEqual(policy.classify("write_project_file", {"path": "a.py", "fix_of": "f1"}),
                         policy.FIX_CODE)
        self.assertEqual(policy.classify("delete_project_file", {}), policy.PROJECT_EDIT)
        self.assertEqual(policy.classify("test_project", {}), policy.SYNTHETIC_TEST)
        self.assertEqual(policy.classify("load_project", {}), policy.FIRST_LOAD)
        self.assertEqual(policy.classify("reload_project", {}), policy.RELOAD)

    def test_retired_names_never_raise_and_are_not_read(self):
        for name in ("save_draft", "validate_draft", "test_algorithm", "run_volume_action",
                     "removed_tool"):
            with self.subTest(name=name):
                self.assertEqual(policy.classify(name, {}), policy.SENSITIVE)
        self.assertEqual(policy.classify(None, {}), policy.SENSITIVE)
        self.assertEqual(policy.classify("preview", None), policy.READ)

    def test_declared_unknown_name_defaults_to_read(self):
        with patch.dict(tools.TOOLS, {"future_read": tools.Tool("future", {}, ())}, clear=False):
            self.assertEqual(policy.classify("future_read", {}), policy.READ)

    def test_every_declared_tool_has_a_valid_class(self):
        for name in tools.TOOLS:
            with self.subTest(name=name):
                self.assertIn(policy.classify(name, {}), TABLE)


if __name__ == "__main__":
    unittest.main()
