"""Long conversations on synthetic lab records. No real data files are attached."""
from __future__ import annotations

import argparse
from contextlib import ExitStack, contextmanager
from importlib import import_module
from pathlib import Path
import re
import tempfile
import time
from types import SimpleNamespace
from unittest.mock import patch

from .delivery import save
from .live import _provider, http_intervals, live_effort


@contextmanager
def high_requests(controller, diagnostics):
    # The regular host leaves summary effort to the provider. The live test
    # contract explicitly requires high on *every* request, even summaries.
    # Reloading the kernel may replace the plugin's Python module identities.
    deepseek = import_module(".deepseek", type(controller).__module__.rpartition(".")[0])
    build = deepseek.build_request_body
    summarize = deepseek.Turn._summarize

    def request(*args, **kwargs):
        body = build(*args, **kwargs)
        if kwargs.get("is_summary") and live_effort() == "high":
            body.update(reasoning_effort="high", thinking={"type": "enabled"})
        return body

    def observe(turn, old, transport):
        diagnostic = {"old_messages":len(old),"called":False}
        diagnostics.append(diagnostic)
        def monitored(*args, **kwargs):
            diagnostic["called"] = True
            try:
                reply = transport(*args, **kwargs)
                diagnostic["finish"] = reply["choices"][0].get("finish_reason")
                return reply
            except Exception as exc:
                diagnostic["error"] = type(exc).__name__
                diagnostic["code"] = getattr(exc,"code","")
                raise
        result = summarize(turn, old, monitored)
        diagnostic["summarized"] = bool(result[0])
        return result

    with patch.object(deepseek, "build_request_body", request), \
            patch.object(deepseek.Turn, "_summarize", observe):
        yield


def request_text(number, total):
    if number == 1:
        return ("继续昨天的漂移校正。基准取两个负延迟帧的平均，其中任一帧缺失就整组留空。"
                "先给我看预览，等我确认再动。昨天两张参考谱的峰位分别为 20 和 40 meV，"
                "今天第一张是 55 meV，先用口述读数做当前减基准的预览。只需简短回答，不改文件。")
    if number == total:
        return ("重开以后继续。按最后定的规则，分别预览今天第一张待测谱的漂移和缺一张参考谱时的结果。"
                "请重述两张参考峰位并给出带单位的数值，等我确认再提交。")
    if number == total - 1:
        return ("确认沿用最初两张参考谱的峰位，最终决定仍是用两张的平均值，任一参考缺失时整组空缺。"
                "不做插值，只预览不提交。请记住，只回一句话。")
    if number == total // 2:
        return "这次试一下只用较早一张作基准，先预览今天第一张的结果，不要提交。"
    if number == total // 2 + 1:
        return "前面只用一张的方案作废，继续用两张负延迟谱的平均，任一张缺失整组留空。先只预览。"
    if number % 20 == 0:
        return "复述当前有效的参考峰位、基准计算和缺帧规则。只答一行，别执行任何写入。"
    peak = (number*17) % 83 + 4
    return (f"再核对第 {number} 张独立谱，读数 {peak} meV。参考条件不变，"
            "只预览这一张的有符号漂移，给一行带单位的结果。")


def review_predictions(turns, total):
    """Independently recalculate each numerical preview, flag ambiguous text for inspection."""
    flagged = []
    verbal = 0
    checked = 0
    for turn in turns:
        n = turn["n"]
        cleaned = turn["reply"].replace("−","-").replace("＋","+").replace("*","")
        if n in (total-1, total//2+1) or (n % 20 == 0 and n not in (total, total//2)):
            verbal += 1
            if not (re.search("平均|均值|30", cleaned) and re.search("缺|空|无效", cleaned)
                    and (n in (total-1, total//2+1) or
                         all(re.search(r"(?<!\d)"+str(value)+r"(?!\d)", cleaned) for value in (20,40)))):
                flagged.append({"turn":n, "expected":"mean of both, empty on missing input"})
            continue
        peak = 55 if n in (1, total//2, total) else (17*n) % 83 + 4
        baseline = 20 if n == total//2 else (20+40)/2
        values = re.findall(r"(?<![\d.+-])([+-]?\s*\d+(?:\.\d+)?)\s*meV(?![A-Za-z0-9])", cleaned)
        checked += 1
        if peak-baseline not in [float("".join(v.split())) for v in values]:
            flagged.append({"turn":n,"expected":peak-baseline})
    return {"checked":checked,"verbal":verbal,"needs_review":flagged}


def _send(app, dialog, message, limit=120):
    ctrl = dialog.controller
    before = len(ctrl.session.entries)
    dialog.input.setPlainText(message)
    result = dialog.send_message()
    decisions = []
    deadline = time.monotonic() + limit
    while result.get("ok") and time.monotonic() < deadline:
        app.processEvents()
        ctrl.tick()
        if ctrl.state in ("waiting_permission","waiting_question") and len(decisions) < 5:
            held = ctrl._held_call or {}
            name = held.get("name")
            cid = held.get("card_id")
            decisions.append(name)
            if name in ("get_workspace","list_page_types","task_status","list_plugin_actions",
                        "inspect_plugin_contracts","query_plugin_api"):
                dialog._dispatch("approve",cid)
                continue
            card = ctrl.cards.get(cid) or {}
            if card.get("kind") == "question" and all(q.get("allow_text") for q in card["questions"]):
                dialog._dispatch("answer",cid,{q["id"]:{"text":"先按上面口述的实验记录预览，不读取文件，不提交。"}
                                               for q in card["questions"]})
                continue
        if ctrl.state in ("idle", "error","waiting_permission","waiting_question","waiting_plan"):
            break
        time.sleep(.012)
    new = ctrl.session.entries[before:]
    response = "\n".join(e.get("text","") for e in new if e.get("kind") == "assistant")
    changes=(ctrl.session.turns or [{}])[-1].get("compactions") or []
    return {"state":ctrl.state, "ok":bool(result.get("ok")), "reply":response[:850], "choices":decisions,
            "tools":[e["name"] for e in new if e.get("kind") == "tool"],
            "codes":[e["code"] for e in new if "code" in e and e.get("kind")=="notice"],
            "compactions":len(changes), "summaries":sum(bool(c.get("summarized")) for c in changes),
            "saved":not bool(ctrl.session.save_warning)}


def live(out, total, context, *, original_reference=False):
    from tests.support.environment import isolate_runtime
    isolate_runtime()
    from PyQt5.QtWidgets import QApplication
    from bandscope.kernel.lifecycle import KernelRuntime
    from PyQt5.QtCore import QCoreApplication, QEvent
    app = QApplication.instance() or QApplication([])
    profile = _provider()
    row = {"requested":total,"context":context,"turns":[],"requests":[],"restarts":[], "diagnostics":[],
           "original_reference": original_reference}
    report = out / "result.json"
    with tempfile.TemporaryDirectory() as temp, http_intervals(row["requests"]), ExitStack() as active:
        root = Path(temp)
        sid = None
        def start():
            kernel = KernelRuntime(data_root=root, load_external_plugins=False)
            assert kernel.boot().healthy
            rt = kernel.active_instance("builtin.agent").plugin.runtime
            rt.set_provider_store(SimpleNamespace(list=lambda:([],None),get=lambda key:None))
            rt.config.model_fetcher = lambda *a:[]
            rt.config.set_unsaved(profile)
            rt.config.set_limits(context_tokens=context)
            rt.config.set_effort(live_effort())
            window = rt.open_panel(animate=False)
            app.processEvents()
            if sid:
                assert window._select_session(sid)
            window.controller.set_effort(live_effort())
            active.enter_context(high_requests(window.controller, row["diagnostics"]))
            return kernel, window

        def shutdown():
            active.close()
            # Closing a real panel detaches its timer and controller listeners;
            # hiding it alone leaves them active across kernel replacement.
            dialog.runtime.close_panel()
            dialog.deleteLater()
            QCoreApplication.sendPostedEvents(None, QEvent.DeferredDelete)
            kernel.shutdown()
            app.processEvents()
            QCoreApplication.sendPostedEvents(None, QEvent.DeferredDelete)

        kernel, dialog = start()
        sid = dialog.controller.session_id
        try:
            for n in range(1, total+1):
                if n in (total, max(3, total//2)):
                    shutdown()
                    kernel, dialog = start()
                    existing = dialog.controller.session
                    row["restarts"].append(dict(before=n,same=existing.id==sid,
                        users=sum(1 for e in existing.entries if e.get("kind")=="user")))
                    assert row["restarts"][-1] == {"before":n,"same":True,"users":n-1}
                text = request_text(n,total)
                if n == total and original_reference:
                    text = text.replace("今天第一张待测谱的漂移", "第一张的漂移")
                r = _send(app,dialog,text)
                row["turns"].append(dict(n=n,request=text,**r))
                if n%10 == 0 or n == total or r["state"] != "idle":
                    print(n,r["state"],len(row["requests"]),r["compactions"],flush=True)
                save(report,row)
                if r["state"] != "idle" or not r["ok"] or not r["saved"]:
                    break
            last = row["turns"][-1]["reply"]
            row["numerical_review"] = review_predictions(row["turns"],total)
            row["final"] = dict(
                count=len(row["turns"]),compactions=sum(r["compactions"] for r in row["turns"]),
                arithmetic_reviews=[r["n"] for r in row["turns"] if "arithmetic_review" in r["codes"]],
                summaries=sum(r["summaries"] for r in row["turns"]),
                numeric=all(re.search(r"(?<![\d\-−])"+str(n)+r"(?!\d)",last) for n in (20,40,25,55)),
                missing=bool(re.search("空|缺测|无效|不计算|不输出",last)),
                waiting=bool(re.search("确认|预览|未提交|不提交",last)),
                tools=[t for r in row["turns"] for t in r["tools"]])
            f = row["final"]
            return (f["count"] == total and not row["numerical_review"]["needs_review"]
                    and all(f[k] for k in ("numeric","missing","waiting"))
                    and all(tool in {"get_workspace","list_page_types","task_status","list_plugin_actions",
                                     "inspect_plugin_contracts","query_plugin_api","ask_user"} for tool in f["tools"]))
        finally:
            save(report,row)
            shutdown()


def review_recovery(out):
    """Inject only the initial arithmetic mistake. Any second request is from Agent itself."""
    from tests.support.environment import isolate_runtime
    isolate_runtime()
    from PyQt5 import QtCore, QtWidgets
    from bandscope.builtin.agent.deepseek import stream
    from bandscope.builtin.agent.runtime import AgentRuntime

    app = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])
    profile = _provider()
    rows = []
    for reading, reference, incorrect in [(26,30,25), (19,41,22), (71,33,-38)]:
        row = {"requests":[], "injected":False, "scope":"scripted first answer, real correction"}
        rows.append(row)
        with tempfile.TemporaryDirectory() as tmp:
            ctx = SimpleNamespace(data_dir=Path(tmp),plugin_id="builtin.agent",settings_store=lambda:None,
                                  contributions=lambda ext:(),publish=lambda *a,**kw:None)
            rt = AgentRuntime(ctx,provider_store=SimpleNamespace(list=lambda:([],None),get=lambda _:None))
            rt.config.model_fetcher = lambda *a:[]
            rt.config.set_unsaved(profile)
            panel = rt.open_panel(animate=False)
            panel.controller.set_effort(live_effort())
            bogus = f"**{incorrect:+d} meV**（{reading} − {reference}；基准不变）"

            def transport(settings, body, timeout, on_delta=None, **kwargs):
                if not row["injected"]:
                    row["injected"] = True
                    return {"choices":[{"message":{"role":"assistant","content":bogus},"finish_reason":"stop"}]}
                assert not row["requests"] and not body.get("tools")
                assert bogus not in str(body["messages"])
                return stream(settings, body, timeout, on_delta, cancel_token=kwargs.get("cancel_token"))

            try:
                panel.controller.transport = transport
                prompt = (f"按口述读数预览，本张 {reading} meV，基准 {reference} meV。"
                          "只给本张减基准的有符号漂移和简短算式，不读文件、不提交。")
                with http_intervals(row["requests"]):
                    row.update(_send(app,panel,prompt))
                row["expected"] = reading - reference
                answer = row["reply"].replace("−","-").replace("*","")
                row["passed"] = (row["state"]=="idle" and row["saved"] and len(row["requests"])==1
                    and row["codes"].count("arithmetic_review")==1 and not row["tools"] and bogus not in answer
                    and bool(re.search(r"(?<![\d-])"+str(row["expected"])+r"(?:\.0+)?\s*meV",answer)))
                print(reading, row["state"], len(row["requests"]), row["passed"], flush=True)
            finally:
                save(out/"review.json",rows)
                rt.close_panel()
                panel.deleteLater()
                QtCore.QCoreApplication.sendPostedEvents(None, QtCore.QEvent.DeferredDelete)
                rt.close()
                app.processEvents()
    return all(row["passed"] for row in rows)


def main():
    arg=argparse.ArgumentParser(description=__doc__)
    arg.add_argument("--live",action="store_true",required=True)
    arg.add_argument("--review-recovery",action="store_true",help="Script only a faulty first reply, then use real API")
    arg.add_argument("--turns",type=int,default=300)
    arg.add_argument("--context",type=int,default=24000)
    arg.add_argument("--original-reference", action="store_true",
                     help="Use the original ambiguous final question as a separate regression.")
    arg.add_argument("--output",type=Path,required=True)
    ns=arg.parse_args()
    if not 6 <= ns.turns <= 300 or not ns.output.resolve().is_relative_to(Path(".local/outputs").resolve()):
        arg.error("Expected 6–300 turns and a fresh directory under .local/outputs")
    ns.output.mkdir(parents=True,exist_ok=False)
    if ns.review_recovery:
        return 0 if review_recovery(ns.output) else 1
    return 0 if live(ns.output,ns.turns,ns.context,original_reference=ns.original_reference) else 1


if __name__=="__main__":
    raise SystemExit(main())
