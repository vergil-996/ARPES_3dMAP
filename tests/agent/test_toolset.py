import unittest

from bandscope.agent import grants, policy, tools
from bandscope.agent.tools import Rejected


class ToolDeclarationTests(unittest.TestCase):
    def test_tool_fields_and_retirement(self):
        self.assertEqual(tools.Tool("d", {}, ()).interaction, False)
        self.assertIsNone(tools.Tool("d", {}, ()).op_class)
        self.assertEqual(tools.LIBRARY_TOOLS,
                         frozenset({"save_draft", "validate_draft", "test_algorithm",
                                    "run_volume_action"}))
        for name in tools.LIBRARY_TOOLS:
            self.assertNotIn(name, tools.TOOLS)
        self.assertEqual(tools.TOOLS["commit_result"].op_class, policy.COMMIT)
        self.assertEqual(tools.TOOLS["write_project_file"].op_class, policy.PROJECT_EDIT)
        self.assertEqual(tools.TOOLS["write_project_file"].version, 1)
        for name in ("list_plugin_actions", "describe_plugin_action", "run_plugin_action"):
            self.assertEqual(tools.TOOLS[name].version, 2)
        for name in ("get_workspace", "describe_page", "observe_plot", "measure", "preview",
                     "commit_result", "manage_view", "create_result", "inspect_controls",
                     "operate_control", "run_selection_edc", "export_1d", "export_map",
                     "task_status", "task_stop"):
            self.assertEqual(tools.TOOLS[name].version, 1)
            self.assertIn(name, tools.TOOLS)
        self.assertIn("plugin_map", tools.TOOLS["export_map"].description)
        self.assertIn("Built-in 2D result pages", tools.TOOLS["export_map"].description)
        self.assertIn("create_axis_slices", tools.TOOLS["query_plugin_api"].description)
        self.assertIn("empty list", tools.TOOLS["list_plugin_actions"].description)

    def test_required_tool_names_exist(self):
        for name in (
            "ask_user", "present_plan", "update_goal", "propose_skill",
            "query_plugin_api", "list_projects", "find_project", "read_project_file",
            "write_project_file", "delete_project_file", "diff_project", "check_project",
            "test_project", "load_project", "reload_project",
            "list_plugin_actions", "describe_plugin_action", "run_plugin_action",
            "run_oneshot_code",
        ):
            self.assertIn(name, tools.TOOLS)
        self.assertEqual(tools.PLUGIN_ACTION["pattern"],
                         r"plugin:[a-z][a-z0-9_-]{1,47}:[a-z][a-z0-9_-]{0,47}")

    def test_is_write_and_scopes(self):
        for name in tools.INTERACTION_TOOLS:
            spec = tools.TOOLS[name]
            self.assertTrue(spec.interaction)
            self.assertEqual(spec.scopes, ())
            self.assertFalse(tools.is_write(name, {}))
            self.assertEqual(tools.required_scopes(name, {}), frozenset())
            self.assertEqual(policy.classify(name, {}), policy.CHOICE)
        for name in ("query_plugin_api", "list_projects", "find_project", "read_project_file",
                     "diff_project", "check_project", "list_plugin_actions",
                     "describe_plugin_action", "get_workspace", "describe_page", "measure",
                     "preview", "run_selection_edc", "task_status", "task_stop",
                     "test_project", "load_project", "reload_project"):
            self.assertFalse(tools.is_write(name, {}), name)
        for name in ("write_project_file", "delete_project_file",
                     "run_plugin_action", "run_oneshot_code", "export_1d",
                     "export_map", "commit_result", "manage_view", "operate_control",
                     "create_result"):
            self.assertTrue(tools.is_write(name, {}), name)
        self.assertFalse(tools.is_write("run_selection_edc", {"register": False}))
        self.assertTrue(tools.is_write("run_selection_edc", {"register": True}))
        self.assertFalse(tools.is_write("ask_user", {"register": True}))
        self.assertEqual(tools.required_scopes("observe_plot", {}),
                         frozenset({grants.REAL, grants.SEND}))
        self.assertEqual(tools.required_scopes("preview", {}), frozenset({grants.REAL}))
        self.assertEqual(tools.required_scopes("preview", {"image": True}),
                         frozenset({grants.REAL, grants.SEND}))
        self.assertEqual(tools.required_scopes("run_plugin_action", {}),
                         frozenset({grants.REAL}))
        self.assertEqual(tools.required_scopes("write_project_file", {}), frozenset())
        self.assertEqual(tools.required_scopes("retired_name", {}), frozenset())

    def test_page_tools_make_target_optional(self):
        page_tools = ("describe_page", "observe_plot", "measure", "preview", "commit_result",
                      "manage_view", "create_result", "inspect_controls", "operate_control",
                      "run_selection_edc", "export_1d", "export_map")
        for name in page_tools:
            spec = tools.TOOLS[name]
            self.assertIn("source_id", spec.properties, name)
            self.assertIn("page_id", spec.properties, name)
            self.assertNotIn("source_id", spec.required, name)
            self.assertNotIn("page_id", spec.required, name)
        tools.TOOLS["describe_page"].validate({})
        tools.TOOLS["inspect_controls"].validate({"section": "main"})
        tools.TOOLS["manage_view"].validate({"action": "zoom", "request_id": "r"})
        tools.TOOLS["run_selection_edc"].validate({"revision": "a" * 24, "request_id": "r"})
        tools.TOOLS["export_1d"].validate({"revision": "a" * 24, "request_id": "r",
                                            "kind": "data", "fmt": "csv", "filename": "a.csv"})
        with self.assertRaises(Rejected):
            tools.TOOLS["describe_page"].validate({"source_id": 5})

    def test_oneshot_code_shape(self):
        tool = tools.TOOLS["run_oneshot_code"]
        valid = {
            "request_id": "req-1",
            "inputs": [{"name": "edc", "kind": "curve", "source_id": "s", "page_id": "p",
                        "revision": "r", "ranges": {"E": [0, 10]}, "frames": [0, 1],
                        "reference": [0]}],
            "code": "result = 1",
            "params": {"window": 2.0},
            "outputs": [{"name": "fit", "kind": "curve", "unit": "eV", "axes": ["E"],
                         "filename": "fit_result.npz"}],
        }
        tool.validate(valid)
        for field in ("request_id", "inputs", "code", "outputs"):
            broken = dict(valid)
            broken.pop(field)
            with self.assertRaises(Rejected):
                tool.validate(broken)
        for changes in (
            {"inputs": []}, {"outputs": []},
            {"inputs": [{"name": "edc", "kind": "curve"}] * 9},
            {"code": "x" * 65537},
            {"outputs": [{"name": "fit", "kind": "curve", "filename": "bad.txt"}]},
            {"inputs": [{"name": "edc", "kind": "bad"}]},
            {"inputs": [{"name": "edc", "kind": "curve", "unknown": 1}]},
            {"inputs": [{"name": "dup", "kind": "curve"}], "outputs": [{"name": "dup", "kind": "curve"}]},
            {"params": {"x": float("nan")}},
        ):
            with self.subTest(changes=str(changes)[:50]):
                broken = dict(valid, **changes)
                with self.assertRaises(Rejected):
                    tool.validate(broken)

    def test_ask_user_shape(self):
        tool = tools.TOOLS["ask_user"]
        question = {
            "id": "q1", "prompt": "比较哪种强度？", "context": "两个选区面积不同",
            "selection": "single",
            "options": [
                {"id": "mean", "label": "平均强度", "reason": "面积不同更适合局部亮度",
                 "recommended": True},
                {"id": "total", "label": "总强度", "reason": "保留面积贡献",
                 "recommended": False},
            ],
            "allow_text": True, "unit": "counts",
        }
        tool.validate({"questions": [question]})
        tool.validate({"questions": [question, dict(question, id="q2")]})
        text_only = dict(question, options=[], allow_text=True)
        tool.validate({"questions": [text_only]})
        for bad in (
            {"questions": []},
            {"questions": [question] * 4},
            {"questions": [dict(question, options=[], allow_text=False)]},
            {"questions": [dict(question, options=question["options"][:1])]},
            {"questions": [dict(question, options=[dict(question["options"][0], id=f"o{i}") for i in range(5)])]},
            {"questions": [question, dict(question)]},
            {"questions": [dict(question, options=[question["options"][0],
                                                    dict(question["options"][1], id="mean")])]},
            {"questions": [dict(question, options=[dict(question["options"][0], recommended=True),
                                                    dict(question["options"][1], recommended=True)])]},
            {"questions": [dict(question, prompt="")]},
            {"questions": [dict(question, context="")]},
            {"questions": [{k: v for k, v in question.items() if k != "context"}]},
            {"questions": [dict(question, selection="many")]},
            {"questions": [{**question, "extra": 1}]},
        ):
            with self.subTest(bad=str(bad)[:60]):
                with self.assertRaises(Rejected):
                    tool.validate(bad)

    def test_plan_goal_and_skill_tools(self):
        plan = {
            "goal": "比较时间演化", "deliverables": ["曲线"], "scope": "两个选区",
            "excluded": ["不导出"], "choices": ["平均强度"], "assumptions": ["能轴已标定"],
            "steps": [{"id": "s1", "text": "计算", "milestone": True}],
            "changes": ["新建结果页"], "verification": "核对帧数与数值",
        }
        tools.TOOLS["present_plan"].validate(plan)
        with self.assertRaises(Rejected):
            tools.TOOLS["present_plan"].validate({k: v for k, v in plan.items() if k != "verification"})
        with self.assertRaises(Rejected):
            tools.TOOLS["present_plan"].validate(
                dict(plan, steps=[{"id": "s1", "text": "a", "milestone": True},
                                  {"id": "s1", "text": "b", "milestone": False}]))
        goal = {
            "criteria": [{"id": "c1", "text": "帧数=10", "state": "passed", "evidence": "count"},
                         {"id": "c2", "text": "可导出", "state": "pending"}],
            "status": "continue", "reason": "还差导出",
        }
        tools.TOOLS["update_goal"].validate(goal)
        with self.assertRaises(Rejected):
            tools.TOOLS["update_goal"].validate(dict(goal, status="done"))
        with self.assertRaises(Rejected):
            tools.TOOLS["update_goal"].validate(dict(goal, criteria=[
                {"id": "c1", "text": "a", "state": "pending"},
                {"id": "c1", "text": "b", "state": "pending"}]))
        with self.assertRaises(Rejected):
            tools.TOOLS["update_goal"].validate(dict(goal, criteria=[
                {"id": "c1", "text": "a", "state": "invented"}]))
        skill = {"source_message_id": "msg-1", "name": "EDC 积分", "summary": "提取 EDC",
                 "body": "1. 检查能量轴\n2. 提取"}
        tools.TOOLS["propose_skill"].validate(skill)
        with self.assertRaises(Rejected):
            tools.TOOLS["propose_skill"].validate(dict(skill, body="x" * 20001))
        with self.assertRaises(Rejected):
            tools.TOOLS["propose_skill"].validate(dict(skill, name=""))

    def test_project_tools_paths_and_baseline(self):
        tools.TOOLS["read_project_file"].validate({"project_id": "demo", "path": "app/dialog.py"})
        for bad_path in ("../secret.py", "/etc/passwd", "C:\\x.py", "a\\b.py", "a//b.py",
                         "./a.py", "a/../b.py"):
            with self.subTest(path=bad_path):
                with self.assertRaises(Rejected):
                    tools.TOOLS["read_project_file"].validate(
                        {"project_id": "demo", "path": bad_path})
        tools.TOOLS["write_project_file"].validate({
            "project_id": "demo", "path": "plugin.json", "content": "{}", "baseline": "abc123",
            "request_id": "w1"})
        with self.assertRaises(Rejected):
            tools.TOOLS["write_project_file"].validate({
                "project_id": "demo", "path": "plugin.json", "content": "{}"})
        with self.assertRaises(Rejected):
            tools.TOOLS["write_project_file"].validate({
                "project_id": "demo", "path": "plugin.json", "content": "{}", "baseline": "abc123"})
        tools.TOOLS["delete_project_file"].validate(
            {"project_id": "demo", "path": "a.py", "request_id": "d1"})
        # 只有写入工具允许空基线，用于创建新工程。
        tools.TOOLS["write_project_file"].validate({
            "project_id": "demo", "path": "plugin.json", "content": "{}", "baseline": "",
            "request_id": "w0"})
        with self.assertRaises(Rejected):
            tools.TOOLS["delete_project_file"].validate(
                {"project_id": "demo", "path": "a.py", "baseline": "", "request_id": "d0"})
        with self.assertRaises(Rejected):
            tools.TOOLS["read_project_file"].validate({"project_id": "demo", "path": ""})
        tools.TOOLS["query_plugin_api"].validate({})
        tools.TOOLS["query_plugin_api"].validate({"query": "actions", "section": "api"})
        tools.TOOLS["find_project"].validate({"name": "背景扣除"})
        tools.TOOLS["test_project"].validate({"project_id": "demo"})
        tools.TOOLS["load_project"].validate({"project_id": "demo"})
        tools.TOOLS["reload_project"].validate({"project_id": "demo"})
        tools.TOOLS["diff_project"].validate({"project_id": "demo", "path": "app.py"})
        tools.TOOLS["check_project"].validate({"project_id": "demo"})
        with self.assertRaises(Rejected):
            tools.TOOLS["run_plugin_action"].validate({
                "action_id": "library:demo", "request_id": "r"})
        tools.TOOLS["run_plugin_action"].validate({
            "action_id": "plugin:demo:fit", "request_id": "r", "params": {"window": 2}})


class ToolsetTests(unittest.TestCase):
    def test_analysis_and_authoring_sets(self):
        analysis = tools.toolset("analysis")
        self.assertEqual(set(analysis), set(tools.ANALYSIS_TOOLS) | set(tools.PLUGIN_ACTION_TOOLS)
                         | set(tools.INTERACTION_TOOLS) | set(tools.TASK_TOOLS))
        self.assertNotIn("run_oneshot_code", analysis)
        self.assertNotIn("write_project_file", analysis)
        self.assertIn("run_oneshot_code", tools.toolset("analysis", oneshot=True))
        authoring = tools.toolset("authoring", oneshot=True)
        self.assertEqual(set(authoring), set(tools.AUTHORING_TOOLS) | set(tools.INTERACTION_TOOLS)
                         | set(tools.TASK_TOOLS))
        for absent in ("get_workspace", "observe_plot", "run_selection_edc", "run_plugin_action",
                       "run_oneshot_code"):
            self.assertNotIn(absent, authoring)

    def test_plan_mode_is_read_only_and_tightens_arguments(self):
        plan = tools.toolset("analysis", "plan", oneshot=True)
        self.assertEqual(set(plan), set(tools.PLAN_ANALYSIS_TOOLS) | set(tools.INTERACTION_TOOLS))
        for forbidden in ("manage_view", "create_result", "operate_control", "commit_result",
                          "export_1d", "export_map", "run_plugin_action", "run_oneshot_code",
                          "write_project_file", "delete_project_file", "test_project",
                          "load_project", "reload_project"):
            self.assertNotIn(forbidden, plan)
        edc = plan["run_selection_edc"]
        base = {"source_id": "s", "page_id": "p", "revision": "r", "request_id": "1"}
        edc.validate(dict(base, register=False))
        edc.validate(base)
        with self.assertRaises(Rejected):
            edc.validate(dict(base, register=True))
        # The shared declaration is not mutated by plan mode.
        tools.TOOLS["run_selection_edc"].validate(dict(base, register=True))
        plan_authoring = tools.toolset("authoring", "plan")
        self.assertEqual(set(plan_authoring),
                         set(tools.PLAN_AUTHORING_TOOLS) | set(tools.INTERACTION_TOOLS))
        for forbidden in ("write_project_file", "delete_project_file", "test_project",
                          "load_project", "reload_project", "run_plugin_action",
                          "run_oneshot_code", "get_workspace"):
            self.assertNotIn(forbidden, plan_authoring)

    def test_chat_only_has_no_workspace_tools(self):
        for mode in ("analysis", "authoring"):
            for builtin in (None, "plan", "goal"):
                chosen = tools.toolset(mode, builtin, oneshot=True, chat_only=True)
                self.assertEqual(set(chosen), set(tools.INTERACTION_TOOLS))
        for name in tools.toolset("analysis", chat_only=True):
            self.assertTrue(tools.TOOLS[name].interaction)

    def test_pure_function_and_plugin_action_restriction(self):
        first = tools.toolset("analysis")
        self.assertEqual(first, tools.toolset("analysis"))
        first.pop("get_workspace")
        self.assertIn("get_workspace", tools.toolset("analysis"))
        self.assertIn("get_workspace", tools.TOOLS)
        actions = ("plugin:demo:fit", "plugin:demo:preview")
        restricted = tools.toolset("analysis", plugin_actions=actions)
        describe = restricted["describe_plugin_action"]
        self.assertEqual(describe.properties["action_id"]["enum"],
                         ["plugin:demo:fit", "plugin:demo:preview"])
        describe.validate({"action_id": "plugin:demo:fit"})
        with self.assertRaises(Rejected):
            describe.validate({"action_id": "plugin:other:run"})
        self.assertNotIn("enum", tools.TOOLS["describe_plugin_action"].properties["action_id"])
        self.assertNotIn("enum", restricted["list_plugin_actions"].properties.get(
            "action_id", {}))
        from_dicts = tools.toolset("analysis", plugin_actions=[
            {"action_id": "plugin:demo:fit"}, {"id": "plugin:demo:preview"}])
        self.assertEqual(from_dicts["run_plugin_action"].properties["action_id"]["enum"], sorted(actions))

    def test_invalid_mode_or_builtin(self):
        with self.assertRaises(ValueError):
            tools.toolset("other")
        with self.assertRaises(ValueError):
            tools.toolset("analysis", "other")

    def test_catalog_digest_changes_with_vocabulary(self):
        self.assertNotEqual(tools.catalog_digest(tools.toolset("analysis")),
                            tools.catalog_digest(tools.toolset("authoring")))


if __name__ == "__main__":
    unittest.main()
