import unittest
from dataclasses import FrozenInstanceError

from bandscope.app.agent_conflicts import (
    ACTION_ALLOW, ACTION_ASK, ACTION_FORK, ACTION_FORK_DRAFT, ACTION_PAUSE_ASK, ACTION_RENAME,
    ACTIONS, EFFECT_CREATE, EFFECT_DATA, EFFECT_DISPLAY, EFFECT_EXPORT, EFFECT_PLUGIN_PROJECT,
    EFFECT_PLUGIN_TRIAL, EFFECT_READ, EFFECT_VIEW, EFFECTS,
    REASON_CREATE_INDEPENDENT, REASON_DATA_DIFFERENT_PARAMS, REASON_DATA_OK, REASON_DATA_SAME_PARAMS,
    REASON_DISPLAY_CHANGED_SINCE_SEEN, REASON_DISPLAY_OK, REASON_DISPLAY_OTHER_SESSION,
    REASON_DISPLAY_SAME_VALUE, REASON_EXPORT_AUTO_RENAMED, REASON_EXPORT_NAME_TAKEN, REASON_EXPORT_OK,
    REASON_PLUGIN_PROJECT_CONFLICT, REASON_PLUGIN_PROJECT_OK, REASON_PLUGIN_TRIAL_CONFLICT,
    REASON_PLUGIN_TRIAL_OK, REASON_READ_SHARED, REASON_SESSION_CLOSED, REASON_TASK_STOPPED, REASON_VIEW_OK,
    ConflictCoordinator, Decision, Operation,
)
from bandscope.app.agent_target import TaskBinding

_FORBIDDEN_MESSAGE_TOKENS = (
    "API", "api", "tool", "error", "0x", "session_id", "task_id", "batch_id", "shared_key",
)


class ConflictCoordinatorTests(unittest.TestCase):
    def setUp(self):
        self.existing = set()
        self.coord = ConflictCoordinator(path_exists=lambda path: path in self.existing)

    def assert_plain(self, decision, forbidden=()):
        self.assertTrue(decision.message.strip())
        for token in _FORBIDDEN_MESSAGE_TOKENS + tuple(forbidden):
            self.assertNotIn(token, decision.message)

    def start(self, session, task="t", page_id="p1", source_id="src1", alias="样品A", title="XY 分布"):
        self.coord.register_session(session)
        binding = TaskBinding(source_id=source_id, page_id=page_id, page_title=title, sample_alias=alias)
        self.coord.note_task_start(session, task, binding)
        return binding

    def start_plain(self, session, task="t"):
        self.coord.register_session(session)
        self.coord.note_task_start(session, task, None)

    def op(self, session, task, effect, **kwargs):
        return Operation(session_id=session, task_id=task, effect=effect, **kwargs)

    # ------------------------------------------------------------ 数据结构与只读/独立计算

    def test_operation_decision_are_immutable_and_validate_known_values(self):
        op = Operation(session_id="s", task_id="t", effect=EFFECT_READ, batch_id="b1",
                       source_id="src", page_id="p", shared_key="k", payload={"a": 1},
                       display_digest="d", auto_name=True)
        with self.assertRaises(FrozenInstanceError):
            op.effect = EFFECT_DATA
        with self.assertRaises(ValueError):
            Operation(session_id="s", task_id="t", effect="unknown")
        decision = Decision(action=ACTION_ALLOW, reason="ok", message="可以。", next_action="继续。")
        with self.assertRaises(FrozenInstanceError):
            decision.action = ACTION_ASK
        with self.assertRaises(ValueError):
            Decision(action="unknown", reason="ok")
        self.assertEqual(set(EFFECTS), {EFFECT_READ, EFFECT_DISPLAY, EFFECT_DATA, EFFECT_CREATE,
                                       EFFECT_VIEW, EFFECT_EXPORT, EFFECT_PLUGIN_PROJECT,
                                       EFFECT_PLUGIN_TRIAL})
        self.assertEqual(set(ACTIONS), {ACTION_ALLOW, ACTION_FORK, ACTION_PAUSE_ASK, ACTION_RENAME,
                                       ACTION_ASK, ACTION_FORK_DRAFT})

    def test_two_sessions_read_same_page_and_independent_create_allowed(self):
        self.start("sA", "tA")
        self.start("sB", "tB")
        first = self.coord.decide(self.op("sA", "tA", EFFECT_READ, source_id="src1", page_id="p1",
                                          display_digest="d0"))
        second = self.coord.decide(self.op("sB", "tB", EFFECT_READ, source_id="src1", page_id="p1",
                                           display_digest="d0"))
        self.assertEqual((first.action, first.reason), (ACTION_ALLOW, REASON_READ_SHARED))
        self.assertEqual((second.action, second.reason), (ACTION_ALLOW, REASON_READ_SHARED))
        created = self.coord.decide(self.op("sB", "tB", EFFECT_CREATE, source_id="src1", page_id="p1"))
        self.assertEqual((created.action, created.reason), (ACTION_ALLOW, REASON_CREATE_INDEPENDENT))
        viewed = self.coord.decide(self.op("sB", "tB", EFFECT_VIEW, page_id="p1"))
        self.assertEqual((viewed.action, viewed.reason), (ACTION_ALLOW, REASON_VIEW_OK))
        for decision in (first, second, created, viewed):
            self.assert_plain(decision, ("sA", "tA", "sB", "tB", "p1", "src1"))

    # ------------------------------------------------------------ 同一张图改成不同/相同配色

    def test_display_different_colors_fork_with_independent_page(self):
        self.start("sA", "tA")
        first = self.coord.decide(self.op("sA", "tA", EFFECT_DISPLAY, source_id="src1", page_id="p1",
                                          payload="gray", display_digest="d0",
                                          page_label="样品A / XY 分布"))
        self.assertEqual((first.action, first.reason), (ACTION_ALLOW, REASON_DISPLAY_OK))
        self.start("sB", "tB")
        second = self.coord.decide(self.op("sB", "tB", EFFECT_DISPLAY, source_id="src1", page_id="p1",
                                           payload="color", display_digest="d0"))
        self.assertEqual((second.action, second.reason), (ACTION_FORK, REASON_DISPLAY_OTHER_SESSION))
        self.assertIn("样品A / XY 分布", second.message)
        self.assertIn("独立页面", second.message)
        self.assertIn("独立页面", second.next_action)
        self.assert_plain(second, ("sA", "tA", "sB", "tB", "p1", "src1", "gray", "color"))

        # 被 fork 的一方没有写原页面；另一方结束后重试可按正常流程放行。
        self.assertTrue(self.coord.note_task_end("sA", "tA"))
        retry = self.coord.decide(self.op("sB", "tB", EFFECT_DISPLAY, source_id="src1", page_id="p1",
                                          payload="color", display_digest="d0"))
        self.assertEqual((retry.action, retry.reason), (ACTION_ALLOW, REASON_DISPLAY_OK))

    def test_display_same_value_allowed_even_when_other_session_wrote_or_bound(self):
        self.start("sA", "tA")
        self.assertEqual(self.coord.decide(self.op("sA", "tA", EFFECT_DISPLAY, page_id="p1",
                                                    payload="gray", display_digest="d0")).action,
                         ACTION_ALLOW)
        self.start("sB", "tB")
        same = self.coord.decide(self.op("sB", "tB", EFFECT_DISPLAY, page_id="p1",
                                         payload="gray", display_digest="d0"))
        self.assertEqual((same.action, same.reason), (ACTION_ALLOW, REASON_DISPLAY_SAME_VALUE))
        self.assert_plain(same, ("sA", "tA", "sB", "tB", "p1"))

    def test_display_conflict_when_other_running_session_only_bound(self):
        self.start("sA", "tA", page_id="p1")
        self.start("sB", "tB", page_id="p1")
        fork = self.coord.decide(self.op("sB", "tB", EFFECT_DISPLAY, page_id="p1",
                                         payload="color", display_digest="d0"))
        self.assertEqual((fork.action, fork.reason), (ACTION_FORK, REASON_DISPLAY_OTHER_SESSION))

    def test_display_user_change_after_last_seen_forks_to_protect_manual_edit(self):
        self.coord.register_session("sA")
        self.coord.note_display_state("p1", "d0", "user")
        self.start("sA", "tA")
        allowed = self.coord.decide(self.op("sA", "tA", EFFECT_DISPLAY, page_id="p1",
                                            payload="gray", display_digest="d0"))
        self.assertEqual(allowed.action, ACTION_ALLOW)
        self.coord.note_display_state("p1", "d1", "user")
        fork = self.coord.decide(self.op("sA", "tA", EFFECT_DISPLAY, page_id="p1",
                                         payload="color", display_digest="d1"))
        self.assertEqual((fork.action, fork.reason), (ACTION_FORK, REASON_DISPLAY_CHANGED_SINCE_SEEN))
        self.assertIn("样品A / XY 分布", fork.message)
        self.assertIn("变化", fork.message)
        self.assert_plain(fork, ("sA", "tA", "p1", "src1", "d0", "d1", "user"))

    def test_display_operation_digest_change_without_note_forks(self):
        self.start("sA", "tA")
        read = self.coord.decide(self.op("sA", "tA", EFFECT_READ, page_id="p1", display_digest="d0"))
        self.assertEqual(read.action, ACTION_ALLOW)
        fork = self.coord.decide(self.op("sA", "tA", EFFECT_DISPLAY, page_id="p1",
                                         payload="gray", display_digest="d1"))
        self.assertEqual((fork.action, fork.reason), (ACTION_FORK, REASON_DISPLAY_CHANGED_SINCE_SEEN))

    def test_display_note_by_running_other_session_forks(self):
        self.coord.note_display_state("p1", "d0", "user")
        self.start("sA", "tA")
        self.start("sB", "tB")
        self.coord.note_display_state("p1", "d1", "sB")
        fork = self.coord.decide(self.op("sA", "tA", EFFECT_DISPLAY, page_id="p1",
                                         payload="gray", display_digest="d1"))
        self.assertEqual((fork.action, fork.reason), (ACTION_FORK, REASON_DISPLAY_CHANGED_SINCE_SEEN))

    def test_display_note_by_ended_session_does_not_force_fork(self):
        self.coord.note_display_state("p1", "d0", "user")
        self.start("sA", "tA")
        self.start("sB", "tB")
        self.coord.note_display_state("p1", "d1", "sA")
        self.coord.note_task_end("sA", "tA")
        allowed = self.coord.decide(self.op("sB", "tB", EFFECT_DISPLAY, page_id="p1",
                                            payload="gray", display_digest="d1"))
        self.assertEqual((allowed.action, allowed.reason), (ACTION_ALLOW, REASON_DISPLAY_OK))

    def test_display_same_task_consecutive_writes_allowed(self):
        self.start("sA", "tA")
        first = self.coord.decide(self.op("sA", "tA", EFFECT_DISPLAY, page_id="p1",
                                          payload="gray", display_digest="d0"))
        second = self.coord.decide(self.op("sA", "tA", EFFECT_DISPLAY, page_id="p1",
                                           payload="color", display_digest="d0"))
        self.assertEqual(first.action, ACTION_ALLOW)
        self.assertEqual((second.action, second.reason), (ACTION_ALLOW, REASON_DISPLAY_OK))
        self.coord.note_display_state("p1", "d1", "sA")
        third = self.coord.decide(self.op("sA", "tA", EFFECT_DISPLAY, page_id="p1",
                                          payload="darker", display_digest="d1"))
        self.assertEqual((third.action, third.reason), (ACTION_ALLOW, REASON_DISPLAY_OK))

    # ------------------------------------------------------------ 共享数据（去噪）

    def test_data_different_denoise_pauses_and_asks(self):
        self.start("sA", "tA")
        self.start("sB", "tB")
        self.start("sC", "tC")
        key = "src1|scope-full"
        first = self.coord.decide(self.op("sA", "tA", EFFECT_DATA, shared_key=key,
                                          payload={"method": "gaussian", "sigma": 1.0}))
        self.assertEqual((first.action, first.reason), (ACTION_ALLOW, REASON_DATA_OK))
        same = self.coord.decide(self.op("sB", "tB", EFFECT_DATA, shared_key=key,
                                         payload={"sigma": 1.0, "method": "gaussian"}))
        self.assertEqual((same.action, same.reason), (ACTION_ALLOW, REASON_DATA_SAME_PARAMS))
        pause = self.coord.decide(self.op("sC", "tC", EFFECT_DATA, shared_key=key,
                                          payload={"method": "median", "sigma": 2.0}))
        self.assertEqual((pause.action, pause.reason), (ACTION_PAUSE_ASK, REASON_DATA_DIFFERENT_PARAMS))
        self.assertIn("数据", pause.message)
        self.assertIn("暂停", pause.message)
        self.assertIn("暂停", pause.next_action)
        self.assert_plain(pause, ("sA", "tA", "sB", "tB", "sC", "tC", key, "gaussian", "median"))
        # B 改成另一组参数也会撞到 A 当前参数，必须暂停而不是悄悄改数据。
        conflict_again = self.coord.decide(self.op("sB", "tB", EFFECT_DATA, shared_key=key,
                                                  payload={"method": "median"}))
        self.assertEqual((conflict_again.action, conflict_again.reason),
                         (ACTION_PAUSE_ASK, REASON_DATA_DIFFERENT_PARAMS))

    def test_data_after_conflicting_session_ends_is_allowed(self):
        self.start("sA", "tA")
        self.start("sB", "tB")
        self.start("sC", "tC")
        key = "src1|scope-full"
        self.assertEqual(self.coord.decide(self.op("sA", "tA", EFFECT_DATA, shared_key=key,
                                                   payload={"sigma": 1})).action, ACTION_ALLOW)
        pause = self.coord.decide(self.op("sB", "tB", EFFECT_DATA, shared_key=key,
                                          payload={"sigma": 2}))
        self.assertEqual(pause.action, ACTION_PAUSE_ASK)
        self.assertEqual(self.coord.decide(self.op("sB", "tB", EFFECT_DATA, shared_key=key,
                                                   payload={"sigma": 2})).action, ACTION_PAUSE_ASK)
        self.coord.note_task_end("sA", "tA")
        allowed = self.coord.decide(self.op("sB", "tB", EFFECT_DATA, shared_key=key,
                                            payload={"sigma": 2}))
        self.assertEqual((allowed.action, allowed.reason), (ACTION_ALLOW, REASON_DATA_OK))
        same = self.coord.decide(self.op("sC", "tC", EFFECT_DATA, shared_key=key,
                                         payload={"sigma": 2}))
        self.assertEqual((same.action, same.reason), (ACTION_ALLOW, REASON_DATA_SAME_PARAMS))
        other_key = self.coord.decide(self.op("sC", "tC", EFFECT_DATA, shared_key="src2|scope",
                                              payload={"sigma": 9}))
        self.assertEqual(other_key.action, ACTION_ALLOW)

    def test_data_same_task_can_update_own_settings_without_other_sessions(self):
        self.start("sA", "tA")
        key = "src1|scope"
        self.assertEqual(self.coord.decide(self.op("sA", "tA", EFFECT_DATA, shared_key=key,
                                                   payload={"sigma": 1})).action, ACTION_ALLOW)
        updated = self.coord.decide(self.op("sA", "tA", EFFECT_DATA, shared_key=key,
                                            payload={"sigma": 2}))
        self.assertEqual((updated.action, updated.reason), (ACTION_ALLOW, REASON_DATA_OK))

    # ------------------------------------------------------------ 插件工程与试用

    def test_plugin_project_conflict_keeps_independent_draft(self):
        self.start_plain("sA", "tA")
        self.start_plain("sB", "tB")
        first = self.coord.decide(self.op("sA", "tA", EFFECT_PLUGIN_PROJECT, shared_key="demo.plugin"))
        self.assertEqual((first.action, first.reason), (ACTION_ALLOW, REASON_PLUGIN_PROJECT_OK))
        draft = self.coord.decide(self.op("sB", "tB", EFFECT_PLUGIN_PROJECT, shared_key="demo.plugin"))
        self.assertEqual((draft.action, draft.reason), (ACTION_FORK_DRAFT, REASON_PLUGIN_PROJECT_CONFLICT))
        self.assertIn("独立草稿", draft.message)
        self.assertIn("不覆盖", draft.message)
        self.assertIn("草稿", draft.next_action)
        self.assert_plain(draft, ("sA", "tA", "sB", "tB", "demo.plugin"))
        other = self.coord.decide(self.op("sB", "tB", EFFECT_PLUGIN_PROJECT, shared_key="other.plugin"))
        self.assertEqual((other.action, other.reason), (ACTION_ALLOW, REASON_PLUGIN_PROJECT_OK))

    def test_plugin_project_against_running_trial_forks_draft(self):
        self.start_plain("sA", "tA")
        self.start_plain("sB", "tB")
        trial = self.coord.decide(self.op("sA", "tA", EFFECT_PLUGIN_TRIAL, shared_key="demo.plugin"))
        self.assertEqual(trial.action, ACTION_ALLOW)
        draft = self.coord.decide(self.op("sB", "tB", EFFECT_PLUGIN_PROJECT, shared_key="demo.plugin"))
        self.assertEqual((draft.action, draft.reason), (ACTION_FORK_DRAFT, REASON_PLUGIN_PROJECT_CONFLICT))

    def test_plugin_trial_conflict_asks_before_replacing_version(self):
        self.start_plain("sA", "tA")
        self.start_plain("sB", "tB")
        first = self.coord.decide(self.op("sA", "tA", EFFECT_PLUGIN_TRIAL, shared_key="demo.plugin"))
        self.assertEqual((first.action, first.reason), (ACTION_ALLOW, REASON_PLUGIN_TRIAL_OK))
        ask = self.coord.decide(self.op("sB", "tB", EFFECT_PLUGIN_TRIAL, shared_key="demo.plugin"))
        self.assertEqual((ask.action, ask.reason), (ACTION_ASK, REASON_PLUGIN_TRIAL_CONFLICT))
        self.assertIn("试用", ask.message)
        self.assertIn("版本", ask.message)
        self.assertIn("不要替换", ask.next_action)
        self.assert_plain(ask, ("sA", "tA", "sB", "tB", "demo.plugin"))
        other = self.coord.decide(self.op("sB", "tB", EFFECT_PLUGIN_TRIAL, shared_key="other.plugin"))
        self.assertEqual((other.action, other.reason), (ACTION_ALLOW, REASON_PLUGIN_TRIAL_OK))
        self.coord.note_task_end("sA", "tA")
        retry = self.coord.decide(self.op("sB", "tB", EFFECT_PLUGIN_TRIAL, shared_key="demo.plugin"))
        self.assertEqual((retry.action, retry.reason), (ACTION_ALLOW, REASON_PLUGIN_TRIAL_OK))

    # ------------------------------------------------------------ 导出同名文件

    def test_export_auto_name_collision_renames_across_three_sessions(self):
        self.start_plain("sA", "tA")
        self.start_plain("sB", "tB")
        self.start_plain("sC", "tC")
        path = "out/result.csv"
        first = self.coord.decide(self.op("sA", "tA", EFFECT_EXPORT, shared_key=path, auto_name=True))
        self.assertEqual((first.action, first.reason), (ACTION_ALLOW, REASON_EXPORT_OK))
        self.assertIn(path, first.message)
        second = self.coord.decide(self.op("sB", "tB", EFFECT_EXPORT, shared_key=path, auto_name=True))
        self.assertEqual((second.action, second.reason), (ACTION_RENAME, REASON_EXPORT_AUTO_RENAMED))
        self.assertNotEqual(second.new_name, path)
        self.assertTrue(second.new_name.endswith("result (2).csv"))
        self.assertIn(second.new_name, second.message)
        self.assertIn(path, second.message)
        self.assertIn(second.new_name, second.next_action)
        self.assert_plain(second, ("sA", "tA", "sB", "tB", "sC", "tC"))
        third = self.coord.decide(self.op("sC", "tC", EFFECT_EXPORT, shared_key=path, auto_name=True))
        self.assertEqual((third.action, third.reason), (ACTION_RENAME, REASON_EXPORT_AUTO_RENAMED))
        self.assertNotEqual(third.new_name, second.new_name)
        self.assertTrue(third.new_name.endswith("result (3).csv"))
        other_dir = self.coord.decide(self.op("sC", "tC", EFFECT_EXPORT, shared_key="out2/result.csv",
                                              auto_name=True))
        self.assertEqual((other_dir.action, other_dir.reason), (ACTION_ALLOW, REASON_EXPORT_OK))

    def test_export_existing_or_occupied_specified_name_asks_without_overwrite(self):
        self.existing.update({"out/taken.csv", "out/taken (2).csv"})
        self.start_plain("sA", "tA")
        self.start_plain("sB", "tB")
        self.start_plain("sC", "tC")
        auto = self.coord.decide(self.op("sA", "tA", EFFECT_EXPORT, shared_key="out/taken.csv",
                                         auto_name=True))
        self.assertEqual((auto.action, auto.reason), (ACTION_RENAME, REASON_EXPORT_AUTO_RENAMED))
        self.assertTrue(auto.new_name.endswith("taken (3).csv"))
        self.assertIn(auto.new_name, auto.message)
        ask = self.coord.decide(self.op("sB", "tB", EFFECT_EXPORT, shared_key="out/taken.csv",
                                        auto_name=False))
        self.assertEqual((ask.action, ask.reason), (ACTION_ASK, REASON_EXPORT_NAME_TAKEN))
        self.assertIn("out/taken.csv", ask.message)
        self.assertIn("不能覆盖", ask.message)
        self.assertIn("文件名", ask.next_action)
        self.assert_plain(ask, ("sA", "tA", "sB", "tB", "sC", "tC"))
        # 询问没有占用路径：后来的自动改名继续往后排。
        later = self.coord.decide(self.op("sC", "tC", EFFECT_EXPORT, shared_key="out/taken.csv",
                                          auto_name=True))
        self.assertEqual(later.action, ACTION_RENAME)
        self.assertTrue(later.new_name.endswith("taken (4).csv"))
        # 新路径被另一任务占用时，用户指定名称同样要询问。
        self.start_plain("sD", "tD")
        first = self.coord.decide(self.op("sA", "tA", EFFECT_EXPORT, shared_key="out/new.csv",
                                          auto_name=False))
        self.assertEqual(first.action, ACTION_ALLOW)
        occupied = self.coord.decide(self.op("sD", "tD", EFFECT_EXPORT, shared_key="out/new.csv",
                                             auto_name=False))
        self.assertEqual((occupied.action, occupied.reason), (ACTION_ASK, REASON_EXPORT_NAME_TAKEN))

    def test_export_same_task_repeat_is_same_request(self):
        self.start_plain("sA", "tA")
        self.start_plain("sB", "tB")
        self.start_plain("sC", "tC")
        path = "out/once.csv"
        first = self.coord.decide(self.op("sA", "tA", EFFECT_EXPORT, shared_key=path, auto_name=True,
                                          batch_id="b1"))
        self.assertEqual((first.action, first.reason), (ACTION_ALLOW, REASON_EXPORT_OK))
        retry = self.coord.decide(self.op("sA", "tA", EFFECT_EXPORT, shared_key=path, auto_name=True,
                                          batch_id="b2"))
        self.assertEqual((retry.action, retry.reason), (ACTION_ALLOW, REASON_EXPORT_OK))
        self.assertEqual(retry.new_name, first.new_name)
        second = self.coord.decide(self.op("sB", "tB", EFFECT_EXPORT, shared_key=path, auto_name=True))
        self.assertEqual(second.action, ACTION_RENAME)
        self.assertTrue(second.new_name.endswith("once (2).csv"))
        second_retry = self.coord.decide(self.op("sB", "tB", EFFECT_EXPORT, shared_key=path,
                                                 auto_name=True))
        self.assertEqual(second_retry, second)
        third = self.coord.decide(self.op("sC", "tC", EFFECT_EXPORT, shared_key=path, auto_name=True))
        self.assertEqual(third.action, ACTION_RENAME)
        self.assertTrue(third.new_name.endswith("once (3).csv"))

    # ------------------------------------------------------------ 释放会话与停止任务

    def test_release_session_clears_all_claims_and_rejects_late_requests(self):
        self.start("sA", "tA")
        data_key = "src1|scope"
        display_gray = self.coord.decide(self.op("sA", "tA", EFFECT_DISPLAY, page_id="p1",
                                                payload="gray", display_digest="d0"))
        self.start("sB", "tB")
        display_fork = self.coord.decide(self.op("sB", "tB", EFFECT_DISPLAY, page_id="p1",
                                                 payload="color", display_digest="d0"))
        self.assertEqual(display_gray.action, ACTION_ALLOW)
        self.assertEqual(display_fork.action, ACTION_FORK)
        self.assertEqual(self.coord.decide(self.op("sA", "tA", EFFECT_DATA, shared_key=data_key,
                                                   payload={"sigma": 1})).action, ACTION_ALLOW)
        self.assertEqual(self.coord.decide(self.op("sB", "tB", EFFECT_DATA, shared_key=data_key,
                                                   payload={"sigma": 2})).action, ACTION_PAUSE_ASK)
        self.assertEqual(self.coord.decide(self.op("sA", "tA", EFFECT_PLUGIN_PROJECT,
                                                   shared_key="plugin.a")).action, ACTION_ALLOW)
        self.assertEqual(self.coord.decide(self.op("sB", "tB", EFFECT_PLUGIN_PROJECT,
                                                   shared_key="plugin.a")).action, ACTION_FORK_DRAFT)
        self.assertEqual(self.coord.decide(self.op("sA", "tA", EFFECT_PLUGIN_TRIAL,
                                                   shared_key="plugin.t")).action, ACTION_ALLOW)
        self.assertEqual(self.coord.decide(self.op("sB", "tB", EFFECT_PLUGIN_TRIAL,
                                                   shared_key="plugin.t")).action, ACTION_ASK)
        self.assertEqual(self.coord.decide(self.op("sA", "tA", EFFECT_EXPORT,
                                                   shared_key="out/shared.csv", auto_name=True)).action,
                         ACTION_ALLOW)
        self.assertTrue(self.coord.release_session("sA"))

        # 释放后不再算冲突方，所有占用清空。
        self.assertEqual(self.coord.decide(self.op("sB", "tB", EFFECT_DISPLAY, page_id="p1",
                                                   payload="color", display_digest="d0")).action,
                         ACTION_ALLOW)
        data_now = self.coord.decide(self.op("sB", "tB", EFFECT_DATA, shared_key=data_key,
                                             payload={"sigma": 2}))
        self.assertEqual((data_now.action, data_now.reason), (ACTION_ALLOW, REASON_DATA_OK))
        project_now = self.coord.decide(self.op("sB", "tB", EFFECT_PLUGIN_PROJECT,
                                                shared_key="plugin.a"))
        self.assertEqual((project_now.action, project_now.reason),
                         (ACTION_ALLOW, REASON_PLUGIN_PROJECT_OK))
        trial_now = self.coord.decide(self.op("sB", "tB", EFFECT_PLUGIN_TRIAL, shared_key="plugin.t"))
        self.assertEqual((trial_now.action, trial_now.reason), (ACTION_ALLOW, REASON_PLUGIN_TRIAL_OK))
        export_now = self.coord.decide(self.op("sB", "tB", EFFECT_EXPORT,
                                               shared_key="out/shared.csv", auto_name=False))
        self.assertEqual((export_now.action, export_now.reason), (ACTION_ALLOW, REASON_EXPORT_OK))
        self.assertFalse(self.coord.release_session("sA"))

        # 已释放会话的迟到请求一律不执行，也不重新占位。
        late = self.coord.decide(self.op("sA", "tA", EFFECT_DATA, shared_key="late-key",
                                         payload={"sigma": 9}))
        self.assertEqual((late.action, late.reason), (ACTION_ASK, REASON_SESSION_CLOSED))
        self.assert_plain(late, ("sA", "tA"))
        late_export = self.coord.decide(self.op("sA", "tA", EFFECT_EXPORT,
                                                shared_key="out/late.csv", auto_name=True))
        self.assertEqual((late_export.action, late_export.reason), (ACTION_ASK, REASON_SESSION_CLOSED))
        check = self.coord.decide(self.op("sB", "tB", EFFECT_EXPORT, shared_key="out/late.csv",
                                          auto_name=True))
        self.assertEqual((check.action, check.reason), (ACTION_ALLOW, REASON_EXPORT_OK))

    def test_task_stopped_late_requests_do_not_block_other_sessions_or_create_claims(self):
        self.start("sA", "tA")
        self.assertEqual(self.coord.decide(self.op("sA", "tA", EFFECT_DISPLAY, page_id="p1",
                                                   payload="gray", display_digest="d0")).action,
                         ACTION_ALLOW)
        self.start("sB", "tB")
        self.assertTrue(self.coord.note_task_end("sA", "tA"))
        self.assertFalse(self.coord.note_task_end("sA", "tA"))
        for effect, kwargs in (
            (EFFECT_DISPLAY, {"page_id": "p1", "payload": "color", "display_digest": "d0"}),
            (EFFECT_DATA, {"shared_key": "late-data", "payload": {"sigma": 3}}),
            (EFFECT_EXPORT, {"shared_key": "out/late.csv", "auto_name": True}),
        ):
            late = self.coord.decide(self.op("sA", "tA", effect, **kwargs))
            self.assertEqual((late.action, late.reason), (ACTION_ASK, REASON_TASK_STOPPED))
            self.assert_plain(late, ("sA", "tA"))
        self.assertEqual(self.coord.decide(self.op("sB", "tB", EFFECT_DISPLAY, page_id="p1",
                                                   payload="color", display_digest="d0")).action,
                         ACTION_ALLOW)
        data_now = self.coord.decide(self.op("sB", "tB", EFFECT_DATA, shared_key="late-data",
                                             payload={"sigma": 3}))
        self.assertEqual((data_now.action, data_now.reason), (ACTION_ALLOW, REASON_DATA_OK))
        export_now = self.coord.decide(self.op("sB", "tB", EFFECT_EXPORT, shared_key="out/late.csv",
                                               auto_name=True))
        self.assertEqual((export_now.action, export_now.reason), (ACTION_ALLOW, REASON_EXPORT_OK))
        # 同一会话可以重新发起同一任务标识，结束后才重新允许。
        self.coord.note_task_start("sA", "tA", None)
        restarted = self.coord.decide(self.op("sA", "tA", EFFECT_READ, page_id="p1"))
        self.assertEqual((restarted.action, restarted.reason), (ACTION_ALLOW, REASON_READ_SHARED))

    def test_three_sessions_display_and_data(self):
        self.start("sA", "tA")
        self.assertEqual(self.coord.decide(self.op("sA", "tA", EFFECT_DISPLAY, page_id="p1",
                                                   payload="gray", display_digest="d0")).action,
                         ACTION_ALLOW)
        self.start("sB", "tB")
        self.assertEqual(self.coord.decide(self.op("sB", "tB", EFFECT_DISPLAY, page_id="p1",
                                                   payload="gray", display_digest="d0")).reason,
                         REASON_DISPLAY_SAME_VALUE)
        self.start("sC", "tC")
        fork = self.coord.decide(self.op("sC", "tC", EFFECT_DISPLAY, page_id="p1",
                                         payload="color", display_digest="d0"))
        self.assertEqual((fork.action, fork.reason), (ACTION_FORK, REASON_DISPLAY_OTHER_SESSION))
        key = "src1|scope"
        self.assertEqual(self.coord.decide(self.op("sA", "tA", EFFECT_DATA, shared_key=key,
                                                   payload="p")).action, ACTION_ALLOW)
        self.assertEqual(self.coord.decide(self.op("sB", "tB", EFFECT_DATA, shared_key=key,
                                                   payload="p")).action, ACTION_ALLOW)
        pause = self.coord.decide(self.op("sC", "tC", EFFECT_DATA, shared_key=key, payload="q"))
        self.assertEqual(pause.action, ACTION_PAUSE_ASK)
        # B 的任务结束后，C 仍受 A 的参数约束，而 B 的占用消失。
        self.coord.note_task_end("sB", "tB")
        still = self.coord.decide(self.op("sC", "tC", EFFECT_DATA, shared_key=key, payload="q"))
        self.assertEqual(still.action, ACTION_PAUSE_ASK)


if __name__ == "__main__":
    unittest.main()
