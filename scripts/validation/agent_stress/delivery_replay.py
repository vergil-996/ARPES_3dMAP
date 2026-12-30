"""Deterministic Qt fault injection, never counted as autonomous model results."""
from __future__ import annotations

import argparse
from contextlib import contextmanager
import json
from pathlib import Path
import tempfile
import time
from types import SimpleNamespace
from unittest.mock import patch

from .delivery import check_files, synthetic_pages, save


def _call(name, args):
    return {"type":"function","function":{"name":name,"arguments":json.dumps(args)}}


@contextmanager
def chat(app, rt, dialog, source, page, calls):
    """Exercise the dialog and controller including the real authorization UI callbacks."""
    from PyQt5.QtCore import QCoreApplication, QEvent
    question = {"id":"sample","prompt":"请选择要导出的样品。","context":"对话中尚未勾选样品。",
                "selection":"single","options":[],"allow_text":True}
    turns = [[_call("ask_user",{"questions":[question]})], [_call("get_workspace",{})]]
    turns.extend(calls)
    delivered = []
    def transport(settings, body, timeout, on_delta=None):
        n = len(delivered)
        pending = turns[n] if n < len(turns) else []
        if n==2:
            assert page in body["messages"][-1]["content"], "missing page after UI selection"
        delivered.append(n)
        message={"role":"assistant","content":"" if pending else "已核对操作记录。"}
        if pending:
            message["tool_calls"]=[dict(item,id=f"{n}-{i}") for i,item in enumerate(pending)]
        return {"choices":[{"message":message,"finish_reason":"tool_calls" if pending else "stop"}]}

    session=dialog.new_session()
    ctrl=dialog.controller
    assert session.work_mode=="analysis" and not dialog.selected_sources()
    ctrl.transport=transport
    def wait(*states):
        end=time.monotonic()+12
        while time.monotonic()<end:
            app.processEvents()
            ctrl.tick()
            if ctrl.state in states:
                return ctrl.state
            time.sleep(.004)
        raise TimeoutError((ctrl.state,states))

    def approve():
        wait("waiting_permission")
        return dialog._dispatch("approve",ctrl._held_call["card_id"])

    def pick(folder=None):
        from PyQt5.QtWidgets import QFileDialog
        wait("waiting_question")
        cid=ctrl._held_call["card_id"]
        assert ctrl.cards[cid].get("precondition")=="export_directory"
        if folder is None:
            return dialog._dispatch("precondition_skip",cid)
        with patch.object(QFileDialog,"getExistingDirectory",return_value=str(folder)):
            return dialog._dispatch("precondition_select",cid)

    def results():
        return [e.get("result") or {} for e in ctrl.session.entries
                if e.get("kind")=="tool" and e.get("name") not in ("ask_user","get_workspace")]

    try:
        dialog.input.setPlainText("把图和表保存下来，已有文件别覆盖。")
        assert dialog.send_message()["ok"]
        wait("waiting_question")
        menu=dialog._source_menu()
        next(action for action in menu.actions() if action.data()==source).trigger()
        menu.deleteLater()
        dialog._dispatch("answer",ctrl._held_call["card_id"],{"sample":{"text":"已勾选。"}})
        approve()
        wait("waiting_permission")
        yield SimpleNamespace(ctrl=ctrl,session=session,approve=approve,wait=wait,pick=pick,results=results)
    finally:
        dialog.delete_session(session.id)
        app.processEvents()
        QCoreApplication.sendPostedEvents(None, QEvent.DeferredDelete)


def peer_cycle(app, kernel, rt, panel, source, pages, root, i):
    """Re-enter from another conversation between reservation and actual publication."""
    service = kernel.active_instance("builtin.export").plugin.service
    export = service.export_page
    name = "双会话 扫描.csv"
    evidence = []
    def request(page_id):
        return _call("export_1d", dict(page_id=page_id, fmt="csv", filename=name,
                                      request_id="same-client-number"))

    for reverse in (False, True):
        folder = root / f"并行 {i} {int(reverse)}"
        folder.mkdir()
        assert panel.set_directory(folder)["ok"]
        ids = list(pages)
        calls = []
        starts = []
        with chat(app, rt, panel, source, ids[0], [[request(ids[0])]]) as a, \
                chat(app, rt, panel, source, ids[1], [[request(ids[1])]]) as b:
            first, second = (b,a) if reverse else (a,b)
            assert a.session.id != b.session.id
            assert first.ctrl.state == second.ctrl.state == "waiting_permission"
            def enter(pid, fmt, path, *args, **kw):
                starts.append(pid)
                assert Path(path).parent == folder and fmt == "csv"
                if len(starts) == 1:
                    assert panel._select_session(second.session.id)
                    panel._dispatch("approve", second.ctrl._held_call["card_id"])
                    assert len(calls) == 1, second.ctrl.state
                receipt = export(pid, fmt, path, *args, **kw)
                calls.append({"page":pid, "name":Path(path).name, "ok":receipt.ok})
                return receipt

            with patch.object(service,"export_page",enter):
                assert panel._select_session(first.session.id)
                first.approve()
                first.wait("idle")
                second.wait("idle")
            assert set(starts) == set(ids) and len(starts) == 2
            assert [c["page"] for c in calls] == starts[::-1]
            assert all(c["ok"] for c in calls)
            assert calls[0]["name"] != name and calls[1]["name"] == name
            checked = check_files(folder,pages,{})
            assert len(checked["files"]) == len(checked["verified_tables"]) == 2
            assert all(checked["verified_tables"][c["page"]] == c["name"] for c in calls)
            for current, actual in ((second,calls[0]),(first,calls[1])):
                assert len(current.results()) == 1 and current.results()[0]["filename"] == actual["name"]
            evidence.append({"reverse":reverse, "entry_order":starts, "return_order":calls,
                             "sessions":[first.session.id,second.session.id],"files":checked["files"]})
    return {"iteration":i, "cases":evidence}


def refusal_cycle(app, kernel, rt, panel, source, page, root, i):
    """One decision per output, even when the model switches the dispatch path."""
    destination = root / f"已授权 {i}"
    destination.mkdir()
    panel.set_directory(destination)
    service = kernel.active_instance("builtin.export").plugin.service
    actual = service.export_page
    writes = []
    def observe(pid, fmt, path, *a, **kw):
        writes.append((pid, fmt, Path(path).name))
        return actual(pid, fmt, path, *a, **kw)

    cases = []
    for reversed_order in (False, True):
        figure = _call("export_1d", dict(page_id=page, filename="图.png", fmt="png", request_id="image"))
        plugin = _call("run_plugin_action", dict(tool_id="builtin.export:export_page",
                       params=dict(page_id=page, target_path="图.png", format_id="png"), request_id="plugin"))
        alternate = _call("export_1d", dict(page_id=page, filename="另一份.svg", fmt="svg", request_id="alt"))
        name = f"数据-{int(reversed_order)}.csv"
        table = _call("export_1d", dict(page_id=page, filename=name, fmt="csv", request_id="csv"))
        pair = [plugin, figure] if reversed_order else [figure, plugin]
        operations = [[pair[0]], [pair[1], alternate, pair[0], table]]
        with patch.object(service, "export_page", observe), \
                chat(app, rt, panel, source, page, operations) as c:
            previous = len(writes)
            old = c.ctrl._held_call["card_id"]
            panel._dispatch("decline", old)
            c.wait("waiting_permission")
            assert c.ctrl._held_call["args"].get("filename") == name
            assert not panel._dispatch("approve", old)["ok"]
            c.approve()
            c.wait("idle")
            replies = c.results()
            assert replies[0]["error_code"] == "declined"
            assert len(replies) == 5 and all(r.get("reason") == "declined_by_user"
                                             and r.get("error_code") == "declined"
                                             and not r["executed"] for r in replies[1:-1])
            assert replies[-1]["ok"] and writes[previous:] == [(page, "csv", name)]
            assert not c.ctrl._declined_exports
            cases.append(dict(plugin_first=reversed_order, rejected_cards=1,
                              suppressed_retries=len(replies)-2, table=name))
    assert sorted(f.suffix for f in destination.iterdir()) == [".csv", ".csv"]
    return {"iteration":i, "cases":cases, "image_writes":0, "table_writes":len(writes)}


def cycle(app, kernel, rt, panel, source, page, root, i):
    folder=root/f"目标 {i}"
    folder.mkdir()
    other=root/f"另一个目录 {i}"
    other.mkdir()
    service=kernel.active_instance("builtin.export").plugin.service
    actual=service.export_page
    writes=[]
    mode=None
    def instrument(*a,**kw):
        outcome=actual(*a,**kw)
        writes.append(bool(outcome.ok))
        if mode=="replace" and outcome.ok:
            Path(outcome.path).write_bytes(b"unrelated content")
        if mode in ("lose","replace") and outcome.ok:
            raise TimeoutError("模拟已写出但响应未送达")
        return outcome

    def operation(filename, request, *, plugin=False):
        if plugin:
            return _call("run_plugin_action",dict(tool_id="builtin.export:export_page",
                         params=dict(page_id=page,format_id="csv",target_path=filename),request_id=request))
        return _call("export_1d",dict(filename=filename,page_id=page,fmt="csv",request_id=request))

    def run(*ops):
        return chat(app,rt,panel,source,page,[[o] for o in ops])

    def clear_folder():
        assert panel.set_directory(None)["ok"]

    with patch.object(service,"export_page",instrument):
        clear_folder()
        with run(operation("取消.csv","skip")) as c:
            c.approve()
            c.pick()
            c.wait("idle")
            assert not writes and c.results()[-1].get("reason")=="cancelled_by_user",c.results()
        # All results below are genuine host actions in an isolated test directory.
        clear_folder()
        with run(operation("换目录.csv","moved")) as c:
            c.approve()
            c.wait("waiting_question")
            panel.set_directory(other)
            c.pick(folder)
            assert not writes and rt.export_dir==other and not list(other.iterdir())
        clear_folder()
        with run(operation("确认前.csv","stale")) as c:
            panel.set_directory(other)
            panel.set_directory(None)
            c.approve()
            assert not writes and c.results()[-1].get("error_code")=="revoked",c.results()
        clear_folder()
        with run(operation("中断.csv","save")) as c:
            c.approve()
            c.wait("waiting_question")
            # Deny only the durable intent, before the exporter is invoked.
            persist=rt.sessions_store.save
            affected=[]
            def full(session):
                if any(e.get("status")=="started" and e.get("kind")=="intent"
                       for e in (session.task or {}).get("pending",())):
                    affected.append(1)
                    raise OSError("模拟提交前磁盘空间不足")
                return persist(session)
            with patch.object(rt.sessions_store,"save",full):
                c.pick(folder)
            c.wait("idle")
            assert affected and not writes and c.results()[-1].get("error_code")=="intent_persist_failed",c.results()
        clear_folder()
        old=folder/"保留旧件.csv"
        old.write_bytes(b"old")
        with run(operation(old.name,"exists")) as c:
            c.approve()
            c.pick(folder)
            c.wait("idle")
            assert c.results()[-1].get("error_code")=="file_exists"
            assert not writes and old.read_bytes()==b"old"
        clear_folder()
        mode="lose"
        with run(operation("丢回执.csv","lost")) as c:
            c.approve()
            c.pick(folder)
            c.wait("idle")
            assert writes==[True] and (folder/"丢回执.csv").is_file()
            assert c.results()[-1].get("reconciled") and c.results()[-1]["ok"],c.results()
        clear_folder()
        mode="replace"
        with run(operation("被替换.csv","replaced")) as c:
            c.approve()
            c.pick(folder)
            c.wait("idle")
            assert (folder/"被替换.csv").read_bytes()==b"unrelated content"
            assert c.results()[-1].get("error_code")=="write_unknown",c.results()
            saved=rt.sessions_store.load(c.session.id)
            assert any(e["state"]=="unknown" for e in saved.task["operations"])
        mode=None
        clear_folder()
        name="同名.csv"
        with run(operation(name,"identical"),operation(name,"identical"),
                 operation("不同.csv","identical")) as c:
            c.approve()
            c.pick(folder)
            for _ in range(2):
                if c.wait("idle","waiting_permission")=="idle":
                    break
                c.approve()
            c.wait("idle")
            outcomes=c.results()
            assert len(outcomes)==3 and outcomes[0]["ok"] and outcomes[1]["ok"],outcomes
            assert outcomes[-1].get("error_code")=="request_conflict",outcomes
            assert writes==[True]*3 and not (folder/"不同.csv").exists()
        clear_folder()
        with run(operation("插件.csv","contribution",plugin=True)) as c:
            c.approve()
            c.pick(folder)
            c.wait("idle")
            assert c.results()[-1]["ok"] and (folder/"插件.csv").is_file(),c.results()
        assert writes==[True]*4 and not list(other.iterdir())
        for f in ("丢回执.csv",name,"插件.csv"):
            assert (folder/f).read_bytes()==(folder/name).read_bytes()
        for branch in ("accept", "cancel", "switch", "revoke"):
            clear_folder()
            filename = f"迟到授权 {branch}.csv"
            with run(operation(filename, branch, plugin=bool(i % 2))) as c:
                previous = len(writes)
                original_card = c.ctrl._held_call["card_id"]
                assert panel.set_directory(folder)["ok"]
                result = c.approve()
                assert result["pending"] and not result["executed"] and len(writes) == previous
                c.wait("waiting_question")
                assert not panel._dispatch("approve", original_card)["ok"]
                if branch == "revoke":
                    clear_folder()
                    panel.set_directory(folder)
                c.pick({"accept": folder, "switch": other, "revoke": folder}.get(branch))
                if branch in ("switch", "revoke"):
                    assert c.results()[-1]["error_code"] == "revoked"
                else:
                    c.wait("idle")
                    assert c.results()[-1].get("ok") == (branch == "accept")
                assert len(writes) == previous + int(branch == "accept")
                assert (folder / filename).exists() == (branch == "accept")
                assert not list(other.iterdir())
    return dict(iteration=i,actions=13,successful_file_writes=len(writes),overwrites=0,wrong_directory=0,
                unknown_verified=True,stale_denied=True,replay_verified=True)


def main():
    from tests.support.environment import isolate_runtime
    isolate_runtime()
    from PyQt5.QtWidgets import QApplication
    from bandscope.kernel.lifecycle import KernelRuntime
    from PyQt5.QtCore import QCoreApplication, QEvent
    from bandscope.builtin.agent.credentials import Provider
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output",required=True,type=Path)
    parser.add_argument("--cycles",type=int,default=1)
    branch = parser.add_mutually_exclusive_group()
    branch.add_argument("--refusals-only", action="store_true")
    branch.add_argument("--same-name", action="store_true")
    args=parser.parse_args()
    out=args.output.resolve()
    if not out.is_relative_to(Path(".local/outputs").resolve()):
        parser.error("Use a new local output directory")
    out.mkdir(parents=True)
    app=QApplication.instance() or QApplication([])
    rows=[]
    with tempfile.TemporaryDirectory() as d:
        root=Path(d)
        kernel=KernelRuntime(data_root=root,load_external_plugins=False)
        panel=None
        try:
            assert kernel.boot().healthy
            rt=kernel.active_instance("builtin.agent").plugin.runtime
            rt.set_provider_store(SimpleNamespace(list=lambda:([],None),get=lambda key:None))
            rt.config.model_fetcher=lambda *a:[]
            rt.config.set_unsaved(Provider("0"*16,"offline","http://localhost","fixture",""))
            source,pages=synthetic_pages(kernel,root,2 if args.same_name else 1)
            panel=rt.open_panel(animate=False)
            app.processEvents()
            verify = peer_cycle if args.same_name else refusal_cycle if args.refusals_only else cycle
            for i in range(1,args.cycles+1):
                rows.append(verify(app,kernel,rt,panel,source,pages if args.same_name else next(iter(pages)),root,i))
                rows[-1]["widgets"] = len(app.allWidgets())
                rows[-1]["sessions"] = len(rt._sessions)
                save(out/"cycles.json",rows)
                if i%10==0 or i==args.cycles:
                    summary = {k:v for k,v in rows[-1].items() if k != "cases"}
                    print(i,summary,flush=True)
        finally:
            if panel is not None:
                rt.close_panel()
                panel.deleteLater()
                QCoreApplication.sendPostedEvents(None,QEvent.DeferredDelete)
            kernel.shutdown()
            app.processEvents()
            QCoreApplication.sendPostedEvents(None,QEvent.DeferredDelete)


if __name__=="__main__":
    main()
