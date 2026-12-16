# -*- coding: utf-8 -*-
r"""R11B Wave 6 live-model driver for QA-2 (model-made probes) and QA-3.

It uses ONLY the saved provider in Windows Credential Manager through the real
BandScope 2.0 Agent stack:
  ProviderStore().list() -> provider.settings() -> AgentConfig -> ChatController
  -> deepseek.stream (real HTTP; no mock transport is installed).

The key is never printed, logged or persisted into the report. This driver is
meant to be run from the repository root with the project venv:

    .venv\Scripts\python.exe scripts/validation/qa_wave6/qa23/run_live_qa23.py --case all

Cases: ping, qa2-empty, qa2-duplicate, qa3-2d, qa3-3d.
If the saved endpoint is unreachable or the model cannot produce a usable plugin
the report records the exact failure evidence instead of claiming success.
"""
from __future__ import annotations

import argparse
import json
import os
import shutil
import sys
import time
import traceback
import uuid
from pathlib import Path
from urllib.parse import urlsplit

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
os.environ.setdefault("MPLBACKEND", "Agg")

REPO_ROOT = Path(__file__).resolve().parents[4]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from PyQt5.QtWidgets import QApplication

from bandscope.builtin.agent import deepseek
from bandscope.builtin.agent.credentials import ProviderStore
from bandscope.kernel.lifecycle import KernelRuntime
from bandscope.kernel.trial import TrialManager

OUT_ROOT = REPO_ROOT / ".local" / "outputs" / "wave6-b"
LIVE_ROOT = OUT_ROOT / "live"
AGGREGATE_REPORT = OUT_ROOT / "live-report.json"

PROJECT_EMPTY = "qa23.model_empty_view"
PROJECT_DUP = "qa23.model_duplicate_view"
PROJECT_FIT = "qa23.dispersion_fit"
PROJECT_RAY = "qa23.ray_peak"

PROMPTS = {
    "ping": (
        "analysis",
        "",
        "只回复 OK 两个字母，不要调用任何工具。",
    ),
    "qa2-empty": (
        "authoring",
        PROJECT_EMPTY,
        "请在 BandScope 2.0 中以插件制作模式从零制作并热加载一个外部插件，工程/插件 id 固定为 qa23.model_empty_view。"
        "先调用 inspect_plugin_contracts 实时查询冻结契约、槽位锚点与范例，再写工程文件；不要修改主程序或内置插件，只能写本工程文件。"
        "需求：在右侧去噪卡片（anchor:card.denoise）下方贡献一个按钮“新增空白视图”；点击按钮时调用 core.workspace.open_empty_view() 新增 Level 1 空白视图槽。"
        "必须满足：空白视图槽不进入页面树；已有 6 个视图时再次点击返回 view_limit 且不覆盖已有视图；停用/卸载插件后按钮自动消失、无全局残留。"
        "请同时编写 tests/selftest.json（数值自测）和 tests/ui_selftest.py（用 TestHarnessDriver 覆盖按钮点击、工作区视图变化、6 格上限语义、热重载与卸载零残留），"
        "运行 test_project / test_plugin_interaction 让全部自测通过后调用 load_project 热加载试用，最后简要报告工程 id、自测结果与加载状态。"
    ),
    "qa2-duplicate": (
        "authoring",
        PROJECT_DUP,
        "请在 BandScope 2.0 中以插件制作模式从零制作并热加载一个外部插件，工程/插件 id 固定为 qa23.model_duplicate_view。"
        "先调用 inspect_plugin_contracts 实时查询冻结契约、槽位锚点与范例，再写工程文件；不要修改主程序或内置插件，只能写本工程文件。"
        "需求：在右侧去噪卡片（anchor:card.denoise）下方贡献一个按钮“复制当前视图”；点击按钮时调用 core.workspace.duplicate_page() 复制当前聚焦视图并打开新视图。"
        "必须满足：副本页面参数、调色与显示状态与原页相互独立（改副本 colormap/display_style/frame_index 不影响原页）；两页共享只读数据输入；"
        "已有 6 个视图时点击仍登记副本页面但不新开视图并返回 view_limit；停用/卸载插件后按钮自动消失、无全局残留。"
        "请同时编写 tests/selftest.json 和 tests/ui_selftest.py（用 TestHarnessDriver 覆盖点击复制、独立调色/参数、共享输入、6 格上限语义与卸载零残留），"
        "运行自测全部通过后调用 load_project 热加载试用，最后简要报告工程 id、自测结果与加载状态。"
    ),
    "qa3-2d": (
        "authoring",
        PROJECT_FIT,
        "请在 BandScope 2.0 中以插件制作模式从零制作并热加载一个陌生科研算法插件，工程/插件 id 固定为 qa23.dispersion_fit。"
        "先调用 inspect_plugin_contracts 实时查询冻结契约、锚点与范例；严禁修改主程序或内置插件，只能写本工程文件。需求："
        "1) 在右侧卡片槽位贡献带参数卡片的色散拟合插件（例如拟合窗口/模型参数，写回页面参数并刷新视图）；"
        "2) 在 2D 原图（builtin:home 的二维视图，页面参数开启能量轴翻转 E 翻转与 Z 旋转）上注册自定义交互工具：用户用鼠标拖 3 个控制点，"
        "通过画布契约的物理坐标映射（遵守 E 翻转/Z 旋转）实时拟合色散曲线，并绘制声明式 2D 叠加层；"
        "3) 注册自定义可持久化页型与交互结果页（PageViewController + 自定义控件），展示拟合残差曲线并实现 export_state/restore_state；"
        "4) 编写 tests/selftest.json（数值拟合自测）与 tests/ui_selftest.py（用 TestHarnessDriver 覆盖：加载合成 2D 数据、拖 3 个控制点、校验拟合与叠加层、"
        "打开独立结果页、热重载状态恢复、卸载清理），运行自测全部通过后调用 load_project 热加载试用；"
        "5) 最后报告工程 id、自测结果与加载状态。"
    ),
    "qa3-3d": (
        "authoring",
        PROJECT_RAY,
        "请在 BandScope 2.0 中以插件制作模式从零制作并热加载一个陌生科研算法插件，工程/插件 id 固定为 qa23.ray_peak。"
        "先调用 inspect_plugin_contracts 实时查询冻结契约、锚点与范例；严禁修改主程序或内置插件，只能写本工程文件。需求："
        "1) 在 4D 数据三维体视图（builtin:home 三维视图）上注册自定义交互工具：沿鼠标 3D 视线射线采样并寻峰（使用 core.canvas/core.data 的射线、物理坐标与数据抓取接口）；"
        "显式区分并校验“当前显示页单帧（displayed_current）”与“时间区间求和（time_interval_sum）”两种口径，两者结果必须不同；"
        "2) 用声明式叠加层绘制 3D 寻峰轨迹（Point3D/Polyline3D/Label3D 等）；"
        "3) 验证拖动不抢占相机（相机仲裁/独占组或事件消费策略，拖动前后相机位姿不变），以及按 Esc 或取消工具时清理临时叠加层；"
        "4) 注册自定义页型并打开独立交互结果页展示寻峰曲线/结果；"
        "5) 编写 tests/selftest.json 与 tests/ui_selftest.py（用 TestHarnessDriver 覆盖 4D 数据加载、3D 射线寻峰、单帧 vs 时间区间求和差异、轨迹叠加层、"
        "拖动不抢相机、Esc 清理、独立结果页与卸载清理），运行自测全部通过后调用 load_project 热加载试用；"
        "6) 最后报告工程 id、自测结果与加载状态。"
    ),
}


class ReadOnlyProviderStore:
    """Read-only view over the single saved provider; never writes the key."""

    def __init__(self, provider) -> None:
        self._provider = provider

    def list(self):
        return [self._provider], self._provider.id

    def get(self, provider_id):
        return self._provider if provider_id == self._provider.id else None

    def save(self, *args, **kwargs):
        raise RuntimeError("read-only provider store")

    def set_active(self, *args, **kwargs):
        raise RuntimeError("read-only provider store")

    def delete(self, *args, **kwargs):
        raise RuntimeError("read-only provider store")


def ensure_app() -> QApplication:
    app = QApplication.instance()
    if app is None:
        app = QApplication(sys.argv[:1])
    return app


def provider_metadata(provider, settings) -> dict:
    url = settings.url()
    return {
        "provider_id": provider.id,
        "provider_name": provider.name,
        "endpoint_scheme": url.scheme,
        "endpoint_host": url.hostname,
        "endpoint_port": url.port,
        "endpoint_has_path": bool(url.path.strip("/")),
        "model": settings.model,
        "key_present": bool(settings.key),
        "key_length": len(settings.key),
    }


def load_saved_provider(provider_id: str = ""):
    providers, active = ProviderStore().list()
    if not providers:
        raise RuntimeError("no saved model provider")
    chosen = None
    if provider_id:
        chosen = next((p for p in providers if p.id == provider_id), None)
        if chosen is None:
            raise RuntimeError("requested provider id not found")
    elif active:
        chosen = next((p for p in providers if p.id == active), None)
    if chosen is None:
        chosen = providers[0]
    settings = chosen.settings()
    metadata = provider_metadata(chosen, settings)
    return chosen, settings, metadata


def direct_transport_probe(settings) -> dict:
    """One real deepseek.stream call to capture the raw transport failure."""
    started = time.monotonic()
    try:
        response = deepseek.stream(
            settings,
            {
                "model": settings.model,
                "messages": [{"role": "user", "content": "只回复 OK 两个字母。"}],
            },
            timeout=15,
        )
        message = response["choices"][0].get("message") or {}
        return {
            "ok": True,
            "duration_s": round(time.monotonic() - started, 3),
            "finish_reason": response["choices"][0].get("finish_reason"),
            "content": str(message.get("content") or "")[:500],
            "usage": response.get("usage") or {},
        }
    except Exception as exc:  # noqa: BLE001
        return {
            "ok": False,
            "duration_s": round(time.monotonic() - started, 3),
            "error_type": type(exc).__name__,
            "error_code": str(getattr(exc, "code", "") or ""),
            "error_message": str(exc)[:500],
        }


def describe_entries(controller) -> list:
    entries = []
    for entry in list(getattr(controller.session, "entries", []) or []):
        text = str(entry.get("text") or "")
        item = {
            "kind": str(entry.get("kind") or ""),
            "text": text[:1200],
        }
        if entry.get("name"):
            item["name"] = str(entry.get("name"))
        result = entry.get("result")
        if isinstance(result, dict):
            item["ok"] = bool(result.get("ok"))
            if result.get("error_code"):
                item["error_code"] = str(result.get("error_code"))
        entries.append(item)
    return entries


def run_case(case: str, provider, settings, meta: dict, timeout: float) -> dict:
    mode, project_id, prompt = PROMPTS[case]
    case_dir = LIVE_ROOT / case
    if case_dir.exists():
        shutil.rmtree(case_dir, ignore_errors=True)
    case_dir.mkdir(parents=True, exist_ok=True)
    data_root = case_dir / "data"
    settings_dir = data_root / "settings"
    settings_dir.mkdir(parents=True, exist_ok=True)
    (settings_dir / "builtin.data.json").write_text(
        json.dumps({"derived_root": str(case_dir / "derived")}, ensure_ascii=False),
        encoding="utf-8",
    )
    os.environ["BANDSCOPE_AGENT_HOME"] = str(case_dir / "agent-home")
    os.environ["BANDSCOPE_PROJECT_ROOT"] = str(case_dir / "plugin-projects")
    report = {
        "case": case,
        "work_mode_requested": mode,
        "project_id": project_id,
        "qt_platform": os.environ.get("QT_QPA_PLATFORM"),
        "provider": dict(meta),
        "transport": "bandscope.builtin.agent.deepseek.stream (real HTTP)",
        "mock_transport": False,
        "prompt": prompt,
        "started_at": time.time(),
        "completed": False,
    }
    app = QApplication.instance() or QApplication(sys.argv[:1])
    runtime = None
    trial_manager = None
    try:
        runtime = KernelRuntime(data_root=data_root)
        receipt = runtime.boot()
        report["kernel_boot_ok"] = bool(receipt.ok and receipt.healthy)
        report["kernel_boot_activated_count"] = len(receipt.activated)
        if not receipt.ok:
            report["error"] = "kernel boot failed: " + json.dumps(receipt.to_dict(), ensure_ascii=False)[:1000]
            return report
        instance = runtime.active_instance("builtin.agent")
        if instance is None:
            report["error"] = "builtin.agent not active after kernel boot"
            return report
        plugin = instance.plugin
        agent = plugin.runtime
        trial_manager = TrialManager(runtime, trial_root=case_dir / "trials")
        report["trial_manager_bound"] = bool(plugin.bind_trial_manager(trial_manager))
        agent.set_provider_store(ReadOnlyProviderStore(provider))
        agent.config.reload(emit=False)
        active_settings = agent.config.settings()
        report["agent_settings_model"] = active_settings.model
        report["agent_settings_endpoint_host"] = urlsplit(active_settings.endpoint).hostname
        report["agent_settings_key_present"] = bool(active_settings.key)
        agent.set_authorization_level("auto")
        agent.export_dir = case_dir / "exports"
        agent.export_dir.mkdir(parents=True, exist_ok=True)
        agent.confirm_callback = lambda prompt_obj: True
        session = agent.create_session(
            "R11B " + case, work_mode=mode, activate=True, persist=False
        )
        controller = agent.controller(session.id)
        report["controller_transport_overridden"] = controller.transport is not None

        started = time.monotonic()
        send_result = controller.send(prompt, wait=False)
        report["send_result"] = dict(send_result) if isinstance(send_result, dict) else send_result
        deadline = started + max(1.0, float(timeout))
        timed_out = False
        permission_rounds = 0
        while True:
            app.processEvents()
            controller.tick()
            state = str(controller.state)
            if state in ("idle", "error"):
                break
            if state in ("waiting_question", "waiting_plan"):
                break
            if state == "waiting_permission":
                open_cards = [
                    card
                    for card in (controller.cards or {}).values()
                    if isinstance(card, dict)
                    and card.get("status") == "open"
                    and card.get("kind") == "permission"
                ]
                if not open_cards or permission_rounds >= 8:
                    break
                permission_rounds += 1
                controller.approve_permission(str(open_cards[-1].get("card_id") or ""))
                continue
            if time.monotonic() >= deadline:
                timed_out = True
                controller.stop()
                break
            time.sleep(0.02)
        report["duration_s"] = round(time.monotonic() - started, 3)
        report["timed_out"] = timed_out
        report["final_state"] = str(controller.state)
        report["last_error"] = str(getattr(controller, "last_error", "") or "")
        report["entries"] = describe_entries(controller)
        report["open_cards"] = [
            {
                "kind": str(card.get("kind") or ""),
                "status": str(card.get("status") or ""),
            }
            for card in (controller.cards or {}).values()
            if isinstance(card, dict) and card.get("status") == "open"
        ]
        try:
            turns = list(getattr(controller.session, "turns", []) or [])
            report["turn_reports"] = [
                {
                    "model": item.get("model"),
                    "endpoint_host": item.get("endpoint_host"),
                    "requests": list(item.get("requests") or []),
                    "tokens": item.get("tokens"),
                }
                for item in turns[-2:]
            ]
        except Exception:
            report["turn_reports"] = []
        if project_id:
            try:
                project_dir = agent.projects.project_dir(project_id)
                report["project_dir"] = str(project_dir)
                if project_dir.is_dir():
                    report["project_files"] = sorted(
                        str(path.relative_to(project_dir)).replace("\\", "/")
                        for path in project_dir.rglob("*")
                        if path.is_file()
                    )
                else:
                    report["project_files"] = []
            except Exception as exc:  # noqa: BLE001
                report["project_files_error"] = f"{type(exc).__name__}: {exc}"
            active_instance = runtime.active_instance(project_id)
            report["active_instance_loaded"] = active_instance is not None
            if active_instance is not None:
                report["active_instance_version"] = active_instance.version
                report["active_instance_is_trial"] = bool(active_instance.is_trial)
        if case == "ping":
            report["direct_transport_probe"] = direct_transport_probe(settings)
        report["completed"] = True
        return report
    except Exception as exc:  # noqa: BLE001
        report["error"] = f"{type(exc).__name__}: {exc}"
        report["traceback"] = traceback.format_exc()
        return report
    finally:
        try:
            if trial_manager is not None:
                trial_manager.end_all()
        except Exception:
            pass
        try:
            if runtime is not None:
                runtime.shutdown()
        except Exception:
            pass
        try:
            app.processEvents()
        except Exception:
            pass
        report["finished_at"] = time.time()


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--case", default="all", choices=["all", "ping", "qa2-empty", "qa2-duplicate", "qa3-2d", "qa3-3d"])
    parser.add_argument("--provider-id", default="")
    parser.add_argument("--timeout", type=float, default=600.0)
    args = parser.parse_args()
    OUT_ROOT.mkdir(parents=True, exist_ok=True)
    LIVE_ROOT.mkdir(parents=True, exist_ok=True)
    try:
        provider, settings, meta = load_saved_provider(args.provider_id)
    except Exception as exc:  # noqa: BLE001
        result = {
            "ok": False,
            "error": f"{type(exc).__name__}: {exc}",
            "provider_available": False,
        }
        AGGREGATE_REPORT.write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 1
    cases = ["ping", "qa2-empty", "qa2-duplicate", "qa3-2d", "qa3-3d"] if args.case == "all" else [args.case]
    results = {}
    for case in cases:
        case_report = run_case(case, provider, settings, meta, args.timeout)
        case_path = LIVE_ROOT / case / "report.json"
        case_path.write_text(json.dumps(case_report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        results[case] = case_report
    aggregate = {
        "generated_at": time.time(),
        "provider": dict(meta),
        "mock_transport": False,
        "cases": {},
    }
    for case, item in results.items():
        aggregate["cases"][case] = {
            "report_path": str(LIVE_ROOT / case / "report.json"),
            "completed": bool(item.get("completed")),
            "final_state": item.get("final_state"),
            "last_error": item.get("last_error"),
            "timed_out": item.get("timed_out"),
            "duration_s": item.get("duration_s"),
            "project_files": item.get("project_files", []),
            "active_instance_loaded": item.get("active_instance_loaded"),
            "direct_transport_probe": item.get("direct_transport_probe"),
            "error": item.get("error"),
        }
    def case_passed(case_name: str, item: dict) -> bool:
        if not item.get("completed"):
            return False
        if item.get("final_state") != "idle" or item.get("last_error") not in ("", None):
            return False
        if case_name == "ping":
            return True
        return bool(item.get("active_instance_loaded"))

    all_passed = all(case_passed(case, item) for case, item in results.items())
    aggregate["all_cases_completed_idle"] = all_passed
    AGGREGATE_REPORT.write_text(json.dumps(aggregate, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    summary = {
        "report": str(AGGREGATE_REPORT),
        "provider": {k: meta[k] for k in ("provider_id", "provider_name", "endpoint_scheme", "endpoint_host", "endpoint_port", "model", "key_present")},
        "cases": {
            case: {
                "completed": item.get("completed"),
                "final_state": item.get("final_state"),
                "last_error": item.get("last_error"),
                "timed_out": item.get("timed_out"),
                "duration_s": item.get("duration_s"),
                "direct_probe": item.get("direct_transport_probe"),
                "error": item.get("error"),
            }
            for case, item in results.items()
        },
    }
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    return 0 if all_passed else 1


if __name__ == "__main__":
    raise SystemExit(main())
