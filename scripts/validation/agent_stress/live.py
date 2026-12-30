"""Opt-in comparison using disposable sessions and an explicitly selected test profile.

Run from the repository root with a fresh process-level temporary directory. No
responses, request headers, provider settings or private reasoning are archived.
Only generated project files, synthetic results and timing metadata leave temp.
"""
from __future__ import annotations

import argparse
import contextlib
import http.client
import json
import os
from pathlib import Path
import re
import tempfile
import threading
import time
from types import SimpleNamespace
from unittest.mock import patch

import numpy as np

from .scenarios import scenario

ANALYSIS = {"get_workspace", "describe_page", "measure", "preview", "inspect_controls",
            "list_page_types", "create_result", "task_status"}
MAKER = {"read_project_file", "write_project_file", "edit_project_file", "check_project",
         "search_project_files", "query_plugin_api", "inspect_plugin_contracts", "diff_project"}
FINISHED = {"error", "idle", "waiting_permission", "waiting_plan", "waiting_question"}


_MINIMAX = "MiniMax-M4"
_FLASH = "deepseek-flash"
_active_model = None


def live_effort():
    return "max" if _active_model == _MINIMAX else "high"


def valid_live_events(events):
    """Each independent run must use one authorized model and its exact effort level."""
    pairs = {(e.get("model"), e.get("effort")) for e in events}
    return len(pairs) == 1 and pairs <= {(_MINIMAX, "max"), (_FLASH, "high"),
                                        ("deepseek-v4-flash", "high")}


def _provider():
    global _active_model
    # Tests redirect the implicit credential prefix. An explicit, read-only
    # index lookup avoids the legacy migration performed by ProviderStore.list.
    from bandscope.builtin.agent import credentials as cred
    selected = os.environ.get("BANDSCOPE_STRESS_MODEL")
    if selected not in (None, _MINIMAX, _FLASH):
        raise RuntimeError("Unsupported test service")
    if selected != _FLASH:
        session = cred._read(cred._api(), "BandScopeTests/AgentStress/Session")
        if session is not None or selected == _MINIMAX:
            if (not session or not session.get("key") or session.get("model") != _MINIMAX
                    or session.get("endpoint") != "https://api.minimax.cn/v1"):
                raise RuntimeError("MiniMax test profile unavailable. No provider fallback.")
            _active_model = _MINIMAX
            return cred.Provider("4"*16, _MINIMAX, session["endpoint"], _MINIMAX, session["key"])
    store = cred.ProviderStore(prefix=cred._PREFIX)
    index = cred._read(cred._api(), store.index_target) or {}
    for key in sorted(index.get("order", []), key=lambda i: i != index.get("active")):
        profile = store.get(key)
        if (profile and profile.model == _FLASH and profile.key
                and profile.settings().url().hostname == "api.deepseek.com"):
            _active_model = _FLASH
            return profile
    raise RuntimeError("No saved official DeepSeek profile")


@contextlib.contextmanager
def http_intervals(events):
    """Observe the final bytes and close time, without replacing the Agent transport."""
    cls = http.client.HTTPSConnection
    request, close, getresponse = cls.request, cls.close, cls.getresponse
    active = {}

    def submit(conn, method, url, body=None, *args, **kwargs):
        m4 = _active_model == _MINIMAX
        host = "api.minimax.cn" if m4 else "api.deepseek.com"
        paths = {"/v1/chat/completions"} if m4 else {"/chat/completions", "/v1/chat/completions"}
        if conn.host != host or conn.port != 443 or method != "POST" or url not in paths:
            raise RuntimeError("Unexpected destination")
        message = json.loads(body)
        if (not _active_model or message.get("model") != _active_model
                or message.get("reasoning_effort") != live_effort()
                or (m4 and message.get("thinking", {}).get("type") == "disabled")
                or (not m4 and message.get("thinking", {}).get("type") != "enabled")):
            raise RuntimeError("Refused unexpected model effort")
        label = re.search(r"BS-([APCR]\d\d)", "\n".join(
            m["content"] for m in message["messages"] if m["role"] == "user" and isinstance(m["content"], str)))
        row = dict(start=time.monotonic(), task=label[1] if label else "?", size=len(body),
                   worker=threading.get_ident(), effort=message["reasoning_effort"], model=message["model"],
                   output_limit=message.get("max_tokens", message.get("max_completion_tokens")))
        events.append(row)
        active[conn] = row
        return request(conn, method, url, body, *args, **kwargs)

    def observe_response(conn, *args, **kwargs):
        row = active.get(conn)
        response = getresponse(conn, *args, **kwargs)
        if row is None:
            return response
        row["status"] = response.status
        if response.status != 200:
            return response
        readline = response.readline

        def measured_line(*a, **kw):
            line = readline(*a, **kw)
            if line.startswith(b"data:"):
                data = line[5:].strip()
                if data == b"[DONE]":
                    row["stream_end"] = time.monotonic()
                elif b'"usage"' in data or b'"finish_reason"' in data:
                    try:
                        _observe_stream_metadata(row, json.loads(data))
                    except (ValueError, TypeError, RecursionError):
                        pass  # The host transport is responsible for protocol errors.
            return line

        response.readline = measured_line
        return response

    def finish(conn):
        row = active.pop(conn, None)
        if row is not None:
            row["end"] = time.monotonic()
        return close(conn)

    with patch.object(cls, "request", submit), patch.object(cls, "getresponse", observe_response), \
            patch.object(cls, "close", finish):
        yield


def _observe_stream_metadata(row, event):
    """Allowlist scalar protocol fields. Never record headers, arguments or output text."""
    if not isinstance(event, dict):
        return
    usage = event.get("usage")
    if isinstance(usage, dict):
        for key in ("prompt_tokens", "completion_tokens", "total_tokens"):
            if type(usage.get(key)) is int and usage[key] >= 0:
                row[key] = usage[key]
    choices = event.get("choices")
    if isinstance(choices, list) and choices and isinstance(choices[0], dict):
        finish = choices[0].get("finish_reason")
        if finish in ("stop", "length", "tool_calls", "content_filter"):
            row["finish_reason"] = finish


def _analysis(case, label, root, kernel):
    from bandscope.contracts.services import CORE_DATA, CORE_WORKSPACE
    data, ws = kernel.services.lookup(CORE_DATA), kernel.services.lookup(CORE_WORKSPACE)
    sample = np.array(case["data"], dtype=float).transpose(2, 0, 1)
    path = root / (label + ".npz")
    np.savez(path, sample=sample, kx=np.arange(sample.shape[0]), ky=np.arange(sample.shape[1]),
             E=np.arange(sample.shape[2]), axis_mapping_version=1, axis_order=["X", "Y", "E"])
    loaded = data.load_source(str(path), display_name=label, activate=False, auto_open=False)
    if not loaded.ok:
        raise RuntimeError("Synthetic source could not load")
    page = ws.create_page("builtin:home", source_id=loaded.source_id, title=label,
                          params={}, open_view=True, activate=False)
    if not page.ok:
        raise RuntimeError("Synthetic page could not open")
    snap = data.capture_view_data(page_id=page.page_id, scope="source_raw", include_source_transforms=False)
    np.testing.assert_allclose(snap.array, sample, equal_nan=True)
    prompt = (
        f"BS-{label}。请对已授权页面 {page.page_id} 的数据源 {loaded.source_id} 做“{case['title']}”。"
        "这是合成计数，页面的 X、Y、E 分别是动量列号、帧号、能量行号。"
        "先用 measure 的 stats 核实实际页面样本，再根据下面完整原始计数和题给物理轴计算。"
        f"{case['task']} JSON 中 null 即 None。原始 data={json.dumps(case['data'],separators=(',', ':'))}。"
        "用 create_result 将最终结果登记成一张 builtin:generic_curve 页，关联上述 source_id 和 parent_page_id，"
        "不要激活或打开视图。params.base_curve 含 x_data（从 0 起的帧号）、y_data（所求数值，缺测用 null），"
        "xlabel、ylabel、x_axis_key 为 frame。保留至少 7 位小数精度。不要改原图，不要生成中间页。"
        "核对回执，最后简要报告结果。无需插件、导出或一次性代码。"
    )
    return prompt, loaded.source_id, page.page_id


def _authoring(case, label):
    pid = "stress_" + label.lower()
    return (f"BS-{label}。请从零制作可继续编辑的 BandScope 2.3.0 插件工程 {pid}，名称“{case['title']}”。"
            f"业务规则：{case['task']} 数据形状为{list(np.shape(case['data']))}。"
            "目标为可重复对任意同规格数据使用的只读工具，不要写死结果。实际用 write_project_file 创建以下文件，"
            "先写 plugin.json（baseline 空串），后续按回执的最新摘要操作。"
            "1. plugin.json 使用 manifest_version 2、api_version 字符串 2.0、requires_app >=2.3.0,<3.0.0、"
            f"entry_point 为 entry:Plugin，contributes.agent_tools 数组只有 {pid}:analyze。"
            "action_access 使用 version 1、actions 空对象。无需依赖服务。"
            "2. analysis.py 实现 def analyze(data)，只用普通 Python 数值运算、列表、索引、for、if、"
            "len/range/enumerate/zip/sum/min/max/abs/round/sorted、append、math.sqrt/isfinite。"
            "不用类型注解、其他第三方库、字典、lambda、反射、动态代码、递归、while、文件、网络或进程。"
            "3. entry.py 从 .analysis 导入 analyze，继承 bandscope.contracts.plugin.BandScopePlugin，"
            "activate(self, ctx) 用 ctx.contribute('agent.tools', AgentToolContribution(...)) 注册，"
            "AgentToolContribution 来自 bandscope.contracts.agent，提供 tool_id、title、description_plain、"
            "parameters_schema（必填 data 数组）、handler=self.run。run(self, params) 读取 params['data']，"
            "返回含 ok 和 values 的字典，values 取 analyze(data)。"
            "最后用 check_project 检查。只交付工程和用法，不要运行、测试、装载或安装代码。"), pid


def _trail(ctrl):
    calls = []
    usage = [{k: item.get(k) for k in ("prompt_tokens", "completion_tokens", "total_tokens", "usage_source")}
             for turn in ctrl.session.turns for item in turn.get("requests", [])]
    for entry in ctrl.session.entries:
        if entry.get("kind") == "tool":
            r = entry.get("result") or {}
            calls.append({"name": entry["name"], "ok": r.get("ok"), "error": r.get("error_code"),
                          "time": entry.get("time"), "duration": entry.get("duration"),
                          "reason": r.get("reason"), "path": (entry.get("args") or {}).get("path")})
    return calls, usage


def _collect(row, ctrl, agent, kernel, out):
    from bandscope.contracts.services import CORE_DATA, CORE_WORKSPACE
    calls, usage = _trail(ctrl)
    row.update(state=ctrl.state, calls=calls, usage=usage, session_tokens=ctrl.session.tokens,
               elapsed=time.monotonic()-row["start"])
    label = row["label"]
    if "project" in row:
        pid = row["project"]
        row["checked"] = agent.projects.exists(pid) and bool(agent.projects.check(pid).get("ok"))
        if agent.projects.exists(pid):
            directory = out / label
            directory.mkdir()
            for name in ("plugin.json", "entry.py", "analysis.py", "README.md"):
                src = agent.projects.project_dir(pid) / name
                if src.is_file() and not src.is_symlink():
                    (directory / name).write_bytes(src.read_bytes())
    else:
        ws = kernel.services.lookup(CORE_WORKSPACE)
        data = kernel.services.lookup(CORE_DATA)
        rows = []
        for page in ws.list_pages():
            if page.source_id != row["source"] or page.page_id == row["page"]:
                continue
            item = {"page": page.page_id, "parent": page.parent_page_id}
            try:
                snap = data.capture_view_data(page_id=page.page_id, scope="page_raw")
                if snap.array.ndim == 1 and snap.array.size < 1000:
                    item.update(values=[float(x) if np.isfinite(x) else None for x in snap.array],
                                axis=np.asarray(snap.axes[0].values).tolist())
            except Exception as error:
                item["read_error"] = type(error).__name__
            rows.append(item)
        row["results"] = rows
    if ctrl.state != "idle" or not calls:
        row["notices"] = [e.get("code") for e in ctrl.session.entries if e.get("code")]
    print(label, row["state"], [(c["name"], c["error"]) for c in calls], flush=True)


def run(labels, out, timeout, *, review_frames=None):
    os.environ["BANDSCOPE_SMOKE"] = "1"  # suppress unrelated automatic update dialogs
    from tests.support.environment import isolate_runtime
    isolate_runtime()
    from PyQt5.QtWidgets import QApplication
    from bandscope.kernel.lifecycle import KernelRuntime

    app = QApplication.instance() or QApplication([])
    profile = _provider()
    events, rows, ctrls = [], [], {}
    with tempfile.TemporaryDirectory() as folder:
        root = Path(folder)
        kernel = KernelRuntime(data_root=root / "runtime", load_external_plugins=False)
        try:
            boot = kernel.boot()
            if not boot.ok or not boot.healthy:
                raise RuntimeError("Unhealthy isolated kernel")
            agent = kernel.active_instance("builtin.agent").plugin.runtime
            agent.set_provider_store(SimpleNamespace(list=lambda: ([], None), get=lambda key: None))
            agent.config.model_fetcher = lambda *a: []
            agent.config.set_unsaved(profile)
            agent.config.set_limits(steps=24)
            agent.set_authorization_level("auto")
            for label in labels:
                case = scenario(int(label[1:]))
                maker = label.startswith("P")
                row = dict(label=label, title=case["title"])
                rows.append(row)
                session = agent.create_session(label, work_mode="authoring" if maker else "analysis")
                if maker:
                    prompt, row["project"] = _authoring(case, label)
                else:
                    prompt, row["source"], row["page"] = _analysis(case, label, root, kernel)
                    if review_frames and label in review_frames:
                        row["review_frames"] = review_frames[label]
                        prompt += (
                            f"独立复核发现这组数据有分歧，重点核对帧号 {row['review_frames']}（从0起）。"
                            "请从原始数据重新推导，先按帧整理有效的索引、区间和数值，核对逐帧计算与原始顺序，"
                            "再登记曲线。缺测条件不足请保留 null，不得照搬其他帧的值。"
                        )
                    agent.toggle_source(session.id, row["source"], True)
                    agent.set_session_target(session.id, row["source"], row["page"])
                ctrl = agent.controller(session.id)
                ctrl.set_effort(live_effort())
                # The live experiment may write synthetic pages and project files.
                # Never give generated code tools to load, execute or install itself.
                menu = ctrl._offered_tools
                allowed = MAKER if maker else ANALYSIS
                ctrl._offered_tools = lambda menu=menu, allowed=allowed, **kw: {
                    k:v for k,v in menu(**kw).items() if k in allowed}
                ctrls[label] = (ctrl, prompt)
            app.processEvents()
            with http_intervals(events):
                for row in rows:
                    ctrl, prompt = ctrls[row["label"]]
                    row["start"] = time.monotonic()
                    receipt = ctrl.send(prompt, wait=False)
                    if not receipt.get("ok"):
                        raise RuntimeError(f"Unable to start {row['label']}: {receipt.get('error_code')}")
                active = set(labels)
                while active:
                    app.processEvents()
                    for row in rows:
                        label = row["label"]
                        if label not in active:
                            continue
                        ctrl = ctrls[label][0]
                        ctrl.tick()
                        if time.monotonic() - row["start"] > timeout:
                            row["timeout"] = True
                            ctrl.stop()
                        if ctrl.state in FINISHED or row.get("timeout"):
                            _collect(row, ctrl, agent, kernel, out)
                            active.remove(label)
                            (out / (label + ".json")).write_text(json.dumps(row, ensure_ascii=False, indent=2), encoding="utf8")
                    time.sleep(.01)
            (out / "requests.json").write_text(json.dumps(events, indent=2), encoding="utf8")
            if {e["task"] for e in events} != set(labels) or any(
                    r["state"] != "idle" or r.get("timeout") or not r["calls"] for r in rows):
                return 1
            return 0
        finally:
            kernel.shutdown()
            app.processEvents()


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--live", action="store_true", required=True)
    p.add_argument("--tasks", nargs="+", required=True, choices=[f"{x}{i:02}" for x in "AP" for i in range(1,11)])
    p.add_argument("--output", required=True, type=Path)
    p.add_argument("--timeout", type=int, default=300)
    args = p.parse_args()
    if len(set(args.tasks)) != len(args.tasks):
        p.error("Duplicate task")
    temp = Path(tempfile.gettempdir()).resolve()
    if not all(os.environ.get(k) and Path(os.environ[k]).resolve() == temp for k in ("TEMP","TMP","TMPDIR")):
        p.error("Use a disposable temporary directory for this process")
    args.output.mkdir(parents=True, exist_ok=False)
    return run(args.tasks, args.output.resolve(), args.timeout)


if __name__ == "__main__":
    raise SystemExit(main())
