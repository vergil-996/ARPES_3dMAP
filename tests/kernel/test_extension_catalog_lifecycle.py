# -*- coding: utf-8 -*-
"""阶段二验收：受控扩展目录、任意顺序加载、热重载句柄失效、依赖与联动暂停/恢复、任务排空。"""
from __future__ import annotations

import threading
import time
import tempfile
import unittest
from pathlib import Path

from bandscope.builtin.data.compute_service import LocalComputeService
from bandscope.contracts.errors import (
    BandScopeError,
    ErrorCode,
    StalePluginInstanceError,
)
from bandscope.contracts.plugin import BandScopePlugin, PluginOrigin
from bandscope.contracts.services import CORE_COMPUTE
from bandscope.kernel import lifecycle, manifest as manifest_module, packaging, registry
from tests.kernel._fixtures import write_plugin


class _FitPanelPlugin(BandScopePlugin):
    """定义 lab_fit:models 扩展点的普通第三方插件。"""

    def __init__(self, version: str = "1.0") -> None:
        self._point_version = version
        self.events = []

    def activate(self, ctx) -> None:
        self.ctx = ctx
        ctx.extensions.define_point(
            "lab_fit:models",
            version=self._point_version,
            description="拟合模型",
            input_validator=lambda x: float(x),
            output_validator=lambda y: float(y),
        )
        ctx.extensions.subscribe("lab_fit:models", lambda ev: self.events.append(dict(ev)))

    def run_model(self, model_id: str, value: float) -> float:
        handle = self.ctx.extensions.resolve("lab_fit:models", model_id)
        return handle.invoke(value)


class _ModelLinesPlugin(BandScopePlugin):
    """向 lab_fit:models 贡献模型的普通第三方插件。"""

    def __init__(self, factor: float = 2.0, *, accepts: str = ">=1,<2", capture_ctx: bool = False) -> None:
        self.factor = factor
        self.accepts = accepts
        self.capture_ctx = capture_ctx
        self.seen_contexts = []

    def activate(self, ctx) -> None:
        self.ctx = ctx

        def _compute(value, inv_ctx):
            if self.capture_ctx:
                self.seen_contexts.append(inv_ctx)
            return value * self.factor

        ctx.extensions.register(
            "lab_fit:models",
            "lab_lines:asymmetric",
            _compute,
            version="1.0",
            accepts=self.accepts,
            entry="asymmetric",
            display_name="非对称线形",
        )


class ManagedExtensionCatalogTests(unittest.TestCase):
    def test_any_order_loading_reload_stale_handle_and_zero_residual(self):
        with tempfile.TemporaryDirectory() as tmp:
            # 1) 正向加载：先定义方，后贡献方
            kernel = lifecycle.KernelRuntime(data_root=Path(tmp) / "fwd")
            try:
                fit = _FitPanelPlugin("1.0")
                lines = _ModelLinesPlugin(2.0, capture_ctx=True)
                kernel.activate_plugin_object(fit, plugin_id="lab_fit", version="1.0.0")
                kernel.activate_plugin_object(lines, plugin_id="lab_lines", version="1.0.0")

                available = fit.ctx.extensions.list("lab_fit:models", available_only=True)
                self.assertEqual([item.contribution_id for item in available], ["lab_lines:asymmetric"])
                old_handle = fit.ctx.extensions.resolve("lab_fit:models", "lab_lines:asymmetric")
                self.assertEqual(old_handle.invoke(3), 6.0)
                # 确认传递的是最小调用上下文，而非其他插件的 PluginContext
                self.assertEqual(len(lines.seen_contexts), 1)
                self.assertEqual(lines.seen_contexts[0].caller_plugin_id, "lab_fit")
                self.assertFalse(hasattr(lines.seen_contexts[0], "register_service"))

                # 旧 contribute / contributions 不得劫持或取回受控点原始对象
                with self.assertRaises(registry.RegistryError):
                    lines.ctx.contribute("lab_fit:models", lambda x: x)
                self.assertEqual(fit.ctx.contributions("lab_fit:models"), ())

                # 热重载贡献方：乘 2 改为乘 5 -> 新句柄返回 15，旧句柄必须失效
                receipt = kernel.reload_plugin("lab_lines", plugin=_ModelLinesPlugin(5.0))
                self.assertTrue(receipt.ok, receipt.message)
                self.assertFalse(old_handle.is_valid())
                with self.assertRaises(StalePluginInstanceError):
                    old_handle.invoke(3)
                new_handle = fit.ctx.extensions.resolve("lab_fit:models", "lab_lines:asymmetric")
                self.assertEqual(new_handle.invoke(3), 15.0)
            finally:
                kernel.shutdown()
            self.assertEqual(kernel.extensions_catalog.point_count(), 0)
            self.assertEqual(kernel.extensions_catalog.contribution_count(), 0)
            self.assertEqual(kernel.extensions_catalog.subscriber_count(), 0)
            self.assertEqual(kernel.events.subscriber_count(), 0)

            # 2) 反向加载：先贡献方，后定义方
            kernel_rev = lifecycle.KernelRuntime(data_root=Path(tmp) / "rev")
            try:
                lines_rev = _ModelLinesPlugin(2.0)
                fit_rev = _FitPanelPlugin("1.0")
                kernel_rev.activate_plugin_object(lines_rev, plugin_id="lab_lines", version="1.0.0")
                # 此时目标点未定义，available_only=True 为空，False 可见不可用原因
                self.assertEqual(lines_rev.ctx.extensions.list("lab_fit:models", available_only=True), ())
                all_before = lines_rev.ctx.extensions.list("lab_fit:models", available_only=False)
                self.assertEqual(len(all_before), 1)
                self.assertFalse(all_before[0].available)
                self.assertIn("尚未定义", all_before[0].unavailable_reason)

                # 后到定义方激活后立即可用
                kernel_rev.activate_plugin_object(fit_rev, plugin_id="lab_fit", version="1.0.0")
                self.assertEqual(fit_rev.run_model("lab_lines:asymmetric", 3), 6.0)
            finally:
                kernel_rev.shutdown()
            self.assertEqual(kernel_rev.extensions_catalog.point_count(), 0)
            self.assertEqual(kernel_rev.extensions_catalog.contribution_count(), 0)

    def test_atomic_activation_failure_emits_no_partial_catalog_events(self):
        with tempfile.TemporaryDirectory() as tmp:
            kernel = lifecycle.KernelRuntime(data_root=Path(tmp) / "data")
            try:
                seen = []
                fit = _FitPanelPlugin("1.0")
                kernel.activate_plugin_object(fit, plugin_id="lab_fit", version="1.0.0")
                fit.ctx.extensions.subscribe("lab_fit:models", lambda ev: seen.append(ev))

                class _BrokenContrib(BandScopePlugin):
                    def activate(self, ctx):
                        ctx.extensions.register("lab_fit:models", "lab_broken:m1", lambda x: x, accepts=">=1,<2")
                        raise RuntimeError("activate boom")

                with self.assertRaises(RuntimeError):
                    kernel.activate_plugin_object(_BrokenContrib(), plugin_id="lab_broken", version="1.0.0")
                self.assertEqual(seen, [], "激活失败不得向外发出半成品变更事件")
                self.assertEqual(fit.ctx.extensions.list("lab_fit:models", available_only=False), ())
            finally:
                kernel.shutdown()


class DependencyGraphAndCycleTests(unittest.TestCase):
    def _manifest(self, pid: str, deps=(), defines=(), version="1.0.0"):
        payload = {
            "manifest_version": 2,
            "id": pid,
            "name": pid,
            "version": version,
            "api_version": "2.0",
            "requires_app": ">=2.0.6,<3.0.0",
            "entry_point": "entry:Plugin",
            "provides_services": [],
            "consumes_services": [],
            "contributes": {},
            "extensions": {
                "defines": list(defines),
                "dependencies": list(deps),
            },
        }
        return manifest_module.require_manifest_payload(payload, origin=PluginOrigin.LOCAL_UNSIGNED)

    def test_transitive_dependencies_order_and_three_plugin_cycle_full_path(self):
        a = self._manifest("p.a", defines=[{"id": "p.a:ep", "version": "1.0"}])
        b = self._manifest("p.b", deps=[{"kind": "extension_point", "target": "p.a:ep", "version": ">=1,<2", "required": True}])
        c = self._manifest("p.c", deps=[{"kind": "plugin", "target": "p.b", "version": ">=1.0.0", "required": True}])
        plan = lifecycle.resolve_activation_order([c, b, a])
        self.assertTrue(plan.ok, plan.message)
        self.assertEqual(plan.order, ("p.a", "p.b", "p.c"))

        # 三个插件成环：A -> B -> C -> A
        ca = self._manifest("cyc.a", deps=[{"kind": "plugin", "target": "cyc.b", "required": True}])
        cb = self._manifest("cyc.b", deps=[{"kind": "plugin", "target": "cyc.c", "required": True}])
        cc = self._manifest("cyc.c", deps=[{"kind": "plugin", "target": "cyc.a", "required": True}])
        cyc_plan = lifecycle.resolve_activation_order([ca, cb, cc])
        self.assertFalse(cyc_plan.ok)
        self.assertEqual(cyc_plan.code, ErrorCode.CYCLIC_DEPENDENCY.value)
        self.assertEqual(len(cyc_plan.cycles), 1)
        self.assertEqual(len(cyc_plan.cycles[0]), 4)  # a -> b -> c -> a
        self.assertEqual(cyc_plan.cycles[0][0], cyc_plan.cycles[0][-1])

        # 可选依赖缺失不阻断启动
        opt = self._manifest("p.opt", deps=[{"kind": "plugin", "target": "nonexistent", "required": False}])
        opt_plan = lifecycle.resolve_activation_order([opt])
        self.assertTrue(opt_plan.ok, opt_plan.message)


class CascadingSuspensionAndTaskDrainTests(unittest.TestCase):
    def _build_pkg(self, root: Path, pid: str, *, version="1.0.0", entry_source: str, extensions=None) -> Path:
        src = write_plugin(
            root / "src",
            pid,
            directory=f"{pid}_{version}",
            version=version,
            entry_source=entry_source,
            manifest_extra={
                "requires_app": ">=2.0.6,<3.0.0",
                "extensions": dict(extensions or {}),
            },
        )
        res = packaging.build_package(src, root / "pkgs")
        return res.path

    def test_cascading_suspend_confirm_restore_manual_disable_and_restart(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            data_root = root / "data"
            fit_pkg = self._build_pkg(
                root,
                "lab.fit",
                entry_source=(
                    "from bandscope.contracts.plugin import BandScopePlugin\n"
                    "class Plugin(BandScopePlugin):\n"
                    "    def activate(self, ctx):\n"
                    "        ctx.extensions.define_point('lab.fit:models', version='1.0')\n"
                ),
                extensions={"defines": [{"id": "lab.fit:models", "version": "1.0"}]},
            )
            toolkit_pkg = self._build_pkg(
                root,
                "lab.toolkit",
                entry_source=(
                    "from bandscope.contracts.plugin import BandScopePlugin\n"
                    "class Plugin(BandScopePlugin):\n"
                    "    def activate(self, ctx):\n"
                    "        ctx.extensions.register('lab.fit:models', 'lab.toolkit:m', lambda x: x * 2, accepts='>=1,<2')\n"
                ),
                extensions={
                    "contributes": [
                        {"point": "lab.fit:models", "accepts": ">=1,<2", "id": "lab.toolkit:m", "version": "1.0", "entry": "m"}
                    ],
                    "dependencies": [{"kind": "extension_point", "target": "lab.fit:models", "required": False}],
                },
            )
            batch_pkg = self._build_pkg(
                root,
                "lab.batch",
                entry_source=(
                    "from bandscope.contracts.plugin import BandScopePlugin\n"
                    "class Plugin(BandScopePlugin):\n"
                    "    def activate(self, ctx):\n"
                    "        self.ctx = ctx\n"
                ),
                extensions={
                    "dependencies": [
                        {"kind": "extension_point", "target": "lab.fit:models", "version": ">=1,<2", "required": True}
                    ]
                },
            )
            runner_pkg = self._build_pkg(
                root,
                "lab.runner",
                entry_source=(
                    "from bandscope.contracts.plugin import BandScopePlugin\n"
                    "class Plugin(BandScopePlugin):\n"
                    "    def activate(self, ctx):\n"
                    "        self.ctx = ctx\n"
                ),
                extensions={
                    "dependencies": [
                        {"kind": "plugin", "target": "lab.batch", "version": ">=1.0.0", "required": True}
                    ]
                },
            )

            kernel = lifecycle.KernelRuntime(data_root=data_root)
            try:
                mgr = kernel.plugin_manager()
                for pkg in (fit_pkg, toolkit_pkg, batch_pkg, runner_pkg):
                    r = mgr.install_package(pkg, ui_confirmed=True)
                    self.assertTrue(r["ok"], r)

                # 未确认联动影响时：拒绝停用且所有插件维持运行
                denied = mgr.set_enabled("lab.fit", False, ui_confirmed=True, cascade_confirmed=False)
                self.assertFalse(denied["ok"])
                self.assertEqual(denied["code"], ErrorCode.CONFIRMATION_REQUIRED.value)
                impact = denied["details"]["impact"]
                self.assertEqual([d["plugin_id"] for d in impact["direct_dependents"]], ["lab.batch"])
                self.assertEqual([d["plugin_id"] for d in impact["indirect_dependents"]], ["lab.runner"])
                self.assertEqual(impact["suspend_order"], ["lab.runner", "lab.batch"])
                self.assertEqual([c["plugin_id"] for c in impact["affected_contributions"]], ["lab.toolkit"])
                self.assertIsNotNone(kernel.active_instance("lab.fit"))
                self.assertIsNotNone(kernel.active_instance("lab.batch"))
                self.assertIsNotNone(kernel.active_instance("lab.runner"))

                # 确认后联动暂停 batch & runner，保留 toolkit 运行（仅其模型贡献不可用）
                ok_dis = mgr.set_enabled("lab.fit", False, ui_confirmed=True, cascade_confirmed=True)
                self.assertTrue(ok_dis["ok"], ok_dis)
                self.assertIsNone(kernel.active_instance("lab.fit"))
                self.assertIsNone(kernel.active_instance("lab.batch"))
                self.assertIsNone(kernel.active_instance("lab.runner"))
                self.assertIsNotNone(kernel.active_instance("lab.toolkit"))
                # toolkit 仍在运行，但模型贡献不可用
                tk_contribs = kernel.extensions_catalog.list_contributions("lab.fit:models", available_only=False)
                self.assertEqual(len(tk_contribs), 1)
                self.assertFalse(tk_contribs[0].available)

                # 暂停期间 enabled 仍为 True，且记录了 suspended_reason
                state = mgr.store.read_state()
                self.assertTrue(state.entries["lab.batch"].enabled)
                self.assertTrue(state.entries["lab.batch"].is_suspended)
                self.assertTrue(state.entries["lab.runner"].enabled)
                self.assertTrue(state.entries["lab.runner"].is_suspended)

                # 用户在暂停期间手动停用 lab.runner -> 恢复依赖后不得擅自重新启用它
                manual = mgr.set_enabled("lab.runner", False, ui_confirmed=True)
                self.assertTrue(manual["ok"], manual)
                self.assertFalse(mgr.store.read_state().entries["lab.runner"].enabled)

                # 恢复 lab.fit -> 自动恢复 lab.batch，但 lab.runner 保持关闭
                ok_en = mgr.set_enabled("lab.fit", True, ui_confirmed=True)
                self.assertTrue(ok_en["ok"], ok_en)
                self.assertIsNotNone(kernel.active_instance("lab.fit"))
                self.assertIsNotNone(kernel.active_instance("lab.batch"))
                self.assertIsNone(kernel.active_instance("lab.runner"))
                self.assertEqual(ok_en["details"]["resumed_plugins"], ["lab.batch"])
            finally:
                kernel.shutdown()

            # 模拟重启：重新启动一个新内核并恢复暂停状态
            kernel2 = lifecycle.KernelRuntime(data_root=data_root)
            try:
                mgr2 = kernel2.plugin_manager()
                # 启用 lab.fit & lab.batch & toolkit 处于已启用态
                for pid in ("lab.fit", "lab.batch", "lab.toolkit"):
                    entry = mgr2.store.read_state().entries[pid]
                    self.assertTrue(entry.enabled)
                    self.assertFalse(entry.is_suspended)
            finally:
                kernel2.shutdown()

    def test_running_task_wait_cancel_and_delayed_exit_blocks_forced_unload(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            v1_pkg = self._build_pkg(
                root,
                "lab.worker",
                version="1.0.0",
                entry_source=(
                    "from bandscope.contracts.plugin import BandScopePlugin\n"
                    "class Plugin(BandScopePlugin):\n"
                    "    def activate(self, ctx):\n"
                    "        ctx.extensions.define_point('lab.worker:op', version='1.0')\n"
                    "        ctx.extensions.register('lab.worker:op', 'lab.worker:fn', lambda x: x * 2, accepts='>=1,<2')\n"
                ),
                extensions={
                    "defines": [{"id": "lab.worker:op", "version": "1.0"}],
                    "contributes": [{"point": "lab.worker:op", "accepts": ">=1,<2", "id": "lab.worker:fn", "version": "1.0", "entry": "fn"}],
                },
            )
            v2_pkg = self._build_pkg(
                root,
                "lab.worker",
                version="2.0.0",
                entry_source=(
                    "from bandscope.contracts.plugin import BandScopePlugin\n"
                    "class Plugin(BandScopePlugin):\n"
                    "    def activate(self, ctx):\n"
                    "        ctx.extensions.define_point('lab.worker:op', version='1.0')\n"
                    "        ctx.extensions.register('lab.worker:op', 'lab.worker:fn', lambda x: x * 5, accepts='>=1,<2')\n"
                ),
                extensions={
                    "defines": [{"id": "lab.worker:op", "version": "1.0"}],
                    "contributes": [{"point": "lab.worker:op", "accepts": ">=1,<2", "id": "lab.worker:fn", "version": "1.0", "entry": "fn"}],
                },
            )
            kernel = lifecycle.KernelRuntime(data_root=root / "data")
            compute = LocalComputeService(max_workers=2)
            kernel.services.register(CORE_COMPUTE, compute, version="2.0", owner_plugin_id="builtin.data", role="core_provider")
            try:
                mgr = kernel.plugin_manager()
                self.assertTrue(mgr.install_package(v1_pkg, ui_confirmed=True)["ok"])

                # 场景 A：延迟响应取消的算法在真正退出前，禁止强卸载（返回 TASK_BUSY，保持 v1 运行）
                started = threading.Event()
                allow_exit = threading.Event()

                def _slow_ignore_cancel(inputs, params, cancel, progress):
                    started.set()
                    allow_exit.wait(timeout=3.0)
                    return "old-done"

                task_a = compute.submit_task(
                    _slow_ignore_cancel,
                    inputs={},
                    params={},
                    owner_plugin_id="lab.worker",
                    data_generation=1,
                )
                self.assertTrue(started.wait(timeout=2.0))

                busy = mgr.install_package(
                    v2_pkg, ui_confirmed=True, replace=True, task_mode="cancel", drain_timeout=0.15
                )
                self.assertFalse(busy["ok"])
                self.assertEqual(busy["code"], ErrorCode.TASK_BUSY.value)
                self.assertEqual(kernel.active_instance("lab.worker").version, "1.0.0")
                # 放行旧线程退出
                allow_exit.set()
                self.assertTrue(compute.wait_for_owner_exit("lab.worker", timeout=2.0))
                compute.resume_owner("lab.worker")

                # 场景 B：默认 wait 模式等待旧版本任务正常算完再切到 v2
                started_b = threading.Event()
                release_b = threading.Event()

                def _normal_finish(inputs, params, cancel, progress):
                    started_b.set()
                    release_b.wait(timeout=2.0)
                    return 42

                task_b = compute.submit_task(
                    _normal_finish,
                    inputs={},
                    params={},
                    owner_plugin_id="lab.worker",
                    data_generation=1,
                )
                self.assertTrue(started_b.wait(timeout=2.0))
                upgrade_res = {}

                def _do_upgrade():
                    upgrade_res["r"] = mgr.install_package(
                        v2_pkg, ui_confirmed=True, replace=True, task_mode="wait", drain_timeout=3.0
                    )

                t = threading.Thread(target=_do_upgrade)
                t.start()
                time.sleep(0.08)
                # 等待期间旧版本仍未切换
                self.assertEqual(kernel.active_instance("lab.worker").version, "1.0.0")
                release_b.set()
                t.join(timeout=5.0)
                self.assertTrue(upgrade_res["r"]["ok"], upgrade_res["r"])
                self.assertEqual(task_b.result(timeout=1.0), 42)
                self.assertEqual(kernel.active_instance("lab.worker").version, "2.0.0")
                # 验证已切换到乘 5
                h = kernel.active_instance("lab.worker").context.extensions.resolve("lab.worker:op", "lab.worker:fn")
                self.assertEqual(h.invoke(3), 15)
            finally:
                compute.close()
                kernel.shutdown()


if __name__ == "__main__":
    unittest.main()
