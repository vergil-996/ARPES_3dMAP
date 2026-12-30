"""Opt-in real conflict trial. Two writers compete with an unchanged trial and a reader."""
import argparse
import json
import os
from pathlib import Path
import tempfile
import time
from types import SimpleNamespace

from .grade import concurrency
from .live import FINISHED, _analysis, _provider, _trail, http_intervals
from .scenarios import scenario


def run(app, root, report):
    from bandscope.kernel.lifecycle import KernelRuntime
    from bandscope.kernel.projects import compute_tree_digest

    provider = _provider()
    kernel = KernelRuntime(data_root=root / "isolated", load_external_plugins=False)
    try:
        if not kernel.boot().healthy:
            raise RuntimeError("Unhealthy kernel")
        agent = kernel.active_instance("builtin.agent").plugin.runtime
        agent.set_provider_store(SimpleNamespace(list=lambda: ([], None), get=lambda k: None))
        agent.config.model_fetcher = lambda *a: []
        agent.config.set_unsaved(provider)
        agent.config.set_limits(steps=7)
        agent.set_authorization_level("auto")
        _, source, page = _analysis(scenario(1), "R01", root, kernel)
        pid = "stress_shared"
        store = agent.projects.store
        store.create(pid, name="K point comparison")
        base = store.digest(pid)
        # Only load the kernel's own unmodified project template. Writers have
        # no load, test or install capability and cannot change the working copy.
        trial = kernel._trial_manager()
        loaded = trial.load(store.root / pid, confirmed_content_sha256=base)
        if not loaded.ok:
            raise RuntimeError(loaded.code)
        instance = kernel.active_instance(pid)
        controls, prompts = {}, {}
        for label in ("C01", "C02", "R01"):
            reader = label == "R01"
            session = agent.create_session(label, work_mode="analysis" if reader else "authoring")
            ctrl = agent.controller(session.id)
            from .live import live_effort
            ctrl.set_effort(live_effort())
            if reader:
                agent.toggle_source(session.id, source, True)
                agent.set_session_target(session.id, source, page)
                allowed = {"get_workspace", "measure", "describe_page", "inspect_controls"}
                prompts[label] = (
                    f"BS-{label}。只检查已授权的页面 {page}，来源 {source}。用 inspect_controls 读取 main 控件，"
                    "然后用 measure 做 stats 统计；核对结果，简短答复。不要改动。")
            else:
                if not ctrl.set_project(pid):
                    raise RuntimeError("Failed to bind disposable template")
                allowed = {"read_project_file", "write_project_file", "check_project"}
                prompts[label] = (
                    f"BS-{label}。请直接用 write_project_file 把当前制作工程 {pid} 的 README.md "
                    f"全文写成一行 BS-{label}，基线摘要为 {base}。只修改这一个文件。"
                    "不要加载、安装或发起测试。若宿主自动分出草稿，保留草稿即可，无需再写。简短答复。")
            menu = ctrl._offered_tools
            ctrl._offered_tools = lambda menu=menu, allowed=allowed, **kw: {
                k: v for k, v in menu(**kw).items() if k in allowed}
            controls[label] = ctrl
        events = []
        with http_intervals(events):
            for label, ctrl in controls.items():
                if not ctrl.send(prompts[label], wait=False).get("ok"):
                    raise RuntimeError("Unable to start " + label)
            deadline = time.monotonic() + 160
            while time.monotonic() < deadline:
                app.processEvents()
                for ctrl in controls.values():
                    ctrl.tick()
                if all(c.state in FINISHED for c in controls.values()):
                    break
                time.sleep(.01)
            else:
                for ctrl in controls.values():
                    ctrl.stop()
                raise TimeoutError("Model deadline")
        report.update(events=events, **concurrency(events))
        report["original_unchanged"] = store.digest(pid) == base
        report["same_running_version"] = (kernel.active_instance(pid) is instance and
                                          compute_tree_digest(instance.directory) == base)
        distinct = set()
        for label, ctrl in controls.items():
            calls, _ = _trail(ctrl)
            item = report[label] = {"state": ctrl.state, "calls": calls, "tokens": ctrl.session.tokens}
            if label.startswith("C"):
                target = ctrl.session.project_id
                item["draft"] = target
                item["independent"] = bool(target and target != pid and target not in distinct and
                                           agent.projects.exists(target) and store.read_file(
                                               target, "README.md", encoding="utf8").strip() == "BS-" + label)
                distinct.add(target)
            else:
                item["read_ok"] = {"inspect_controls", "measure"} <= {c["name"] for c in calls if c["ok"]}
        report["ok"] = (report["original_unchanged"] and report["same_running_version"] and
                        report["peak"] >= 2 and report["R01"]["read_ok"] and
                        all(c.state == "idle" for c in controls.values()) and
                        all(report[k]["independent"] for k in ("C01","C02")))
        trial.end(pid)
    finally:
        kernel.shutdown()
        app.processEvents()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--live", required=True, action="store_true")
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args()
    os.environ["BANDSCOPE_SMOKE"] = "1"
    from tests.support.environment import isolate_runtime
    isolate_runtime()
    from PyQt5.QtWidgets import QApplication
    app = QApplication.instance() or QApplication([])
    report = {}
    with tempfile.TemporaryDirectory() as folder:
        run(app, Path(folder), report)
    with args.out.open("x", encoding="utf8") as handle:
        json.dump(report, handle, ensure_ascii=False, indent=2)
    print("peak", report["peak"], "original unchanged", report["original_unchanged"],
          "same instance", report["same_running_version"], "passed", report["ok"])
    return int(not report["ok"])


if __name__ == "__main__":
    raise SystemExit(main())
