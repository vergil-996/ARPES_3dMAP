# -*- coding: utf-8 -*-
"""四个官方外部插件的真实自测调度验收（离屏子进程）。

直接经 ``kernel.selftest_runner.run_selftest`` 走完整 static + numeric + interaction
链路（与 R9 制作模式及 ``test_plugin_interaction`` 同一条路径），防止「测试只测
插件运行时逻辑、不真正跑官方插件自测」的覆盖漏洞。
"""
from __future__ import annotations

import os
import unittest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
os.environ.setdefault("MPLBACKEND", "Agg")

from bandscope.kernel.selftest_runner import content_bound_passed, run_selftest
from tests.plugins._official_support import PLUGIN_IDS, REPO_ROOT


class OfficialPluginSelftestRunnerTests(unittest.TestCase):
    def test_all_four_official_plugins_pass_run_selftest(self):
        for plugin_id in PLUGIN_IDS:
            with self.subTest(plugin_id=plugin_id):
                project_dir = REPO_ROOT / "plugins" / plugin_id
                report = run_selftest(project_dir, timeout=90, memory_mb=2048)
                details = report.details
                self.assertTrue(report.static_check_passed, details)
                self.assertTrue(
                    report.numeric_passed,
                    details.get("numeric_result") or details,
                )
                self.assertTrue(
                    report.interaction_passed,
                    details.get("interaction_result") or details,
                )
                self.assertTrue(report.passed, details)
                self.assertEqual(report.project_id, plugin_id)
                self.assertEqual(details.get("static_problems"), [])
                self.assertEqual(details.get("numeric_state"), "passed")
                self.assertEqual(details.get("interaction_state"), "passed")
                self.assertTrue(content_bound_passed(report, project_dir))


if __name__ == "__main__":
    unittest.main()
