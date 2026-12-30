"""Opt-in deterministic persistence checks. Only loopback HTTP and disposable sessions."""
from __future__ import annotations

from contextlib import contextmanager
import argparse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import threading
import time
from types import SimpleNamespace
from unittest.mock import patch
import zipfile

from .delivery import save


@contextmanager
def endpoint(name):
    from bandscope.builtin.agent.credentials import Provider

    class Receiver(BaseHTTPRequestHandler):
        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers["content-length"])))
            received.append(json.dumps(body, ensure_ascii=False))
            item = {"role":"assistant","content":f"{name} 已收到预览请求，未提交。"}
            if body.get("stream"):
                chunk = {"choices":[{"delta":item,"index":0,"finish_reason":"stop"}]}
                content = ("data: "+json.dumps(chunk)+"\n\ndata: [DONE]\n\n").encode()
                media = "text/event-stream"
            else:
                content = json.dumps({"choices":[{"message":item,"finish_reason":"stop"}]}).encode()
                media = "application/json"
            self.send_response(200)
            self.send_header("Content-Type",media)
            self.send_header("Content-Length",str(len(content)))
            self.end_headers()
            self.wfile.write(content)

        def log_message(self,*args):
            pass

    received = []
    with ThreadingHTTPServer(("127.0.0.1",0),Receiver) as server:
        thread = threading.Thread(target=server.serve_forever,daemon=True)
        thread.start()
        try:
            yield Provider(name*16,name,"http://127.0.0.1:%d/v1"%server.server_port,
                           "same-local-model",""),received
        finally:
            server.shutdown()
            thread.join(5)


def boundary(root):
    from bandscope.builtin.agent import export
    from bandscope.builtin.agent.sessions import _MAX_FILE, Session, SessionStore
    store = SessionStore(root)
    session = Session()
    for i in range(300):
        session.entries.extend([{"kind":"user","text":f"第{i+1}轮审核 Only-Local-Decision"},
                                {"kind":"assistant","text":"x"*54000}])
    sent = session.entries[-1]
    sent["text"] += "x"*(_MAX_FILE - 1 - len(json.dumps(session.to_dict(),ensure_ascii=False).encode()))
    path = root/(session.id+".json")
    test = []
    for delta in (-1,0,1):
        if delta > -1:
            sent["text"] += "x"
        size = len(json.dumps(session.to_dict(),ensure_ascii=False).encode())
        assert size == _MAX_FILE+delta
        try:
            store.save(session)
            assert delta <= 0
        except OSError:
            assert delta == 1 and session.save_warning
        after = store.load(session.id)
        assert after and len(after.entries)==600
        assert path.stat().st_size == min(_MAX_FILE,size)
        assert len(after.entries[-1]["text"]) == len(sent["text"])-int(delta==1)
        test.append({"input":size,"saved":path.stat().st_size,
                     "visible_failure":bool(session.save_warning),"entries":len(after.entries)})
    assert not list(root.glob("*.tmp"))
    sent["text"]="OK"
    session.entries[0]["text"] = "contact-fixture@example.org D:\\labprivate\\trial.txt"
    secret = "synthetic-token-123456789"
    session.entries.append({"kind":"assistant","text":secret})
    session.recipient_contexts["f"*32] = {"messages":[{"role":"user","content":"OTHER-RECIPIENT"}]}
    bundle = export.build(session,secrets=[secret])
    zip_path = root/"evidence.zip"
    export.write_bundle(zip_path,bundle)
    with zipfile.ZipFile(zip_path) as z:
        assert len(z.namelist())==6
        for n in z.namelist():
            text=z.read(n).decode("utf8")
            assert not any(word in text for word in (secret,"OTHER-RECIPIENT","contact-fixture@","labprivate")), n
    assert session.entries[-1]["text"]==secret
    store.save(session)
    assert not session.save_warning
    return {"size_boundary":test,"redacted_files":6,"recovered":True}


def exercise_handoff(app, root, rounds, out):
    from PyQt5 import QtCore, QtWidgets
    from bandscope.builtin.agent.runtime import AgentRuntime
    from .author import existing
    with endpoint("a") as (a,in_a), endpoint("b") as (b,in_b):
        providers = {a.id:a,b.id:b}
        datasets = [SimpleNamespace(source_id=f"sample-{i}", display_name=f"SOURCE-CANARY-{i}")
                    for i in (1, 2)]
        pid = "profile_canary"
        def start(sid=None):
            ctx=SimpleNamespace(data_dir=root,plugin_id="builtin.agent",settings_store=lambda:None,
                                contributions=lambda ext:(),publish=lambda *a,**kw:None)
            store=SimpleNamespace(active=a.id, get=providers.get)
            store.list=lambda:([a,b],store.active)
            store.set_active=lambda key:setattr(store,"active",key)
            rt=AgentRuntime(ctx,provider_store=store)
            rt.workspace = SimpleNamespace(list_sources=lambda: datasets, list_pages=lambda: [],
                                           list_views=lambda: [], active_page=lambda: None,
                                           active_view=lambda: None)
            rt.config.model_fetcher=lambda *a:[]
            rt.config.reload()
            window=rt.open_panel(animate=False)
            app.processEvents()
            if sid:
                assert window._select_session(sid)
            return rt,window

        def finish():
            nonlocal dialog,rt
            rt.close_panel()
            dialog.deleteLater()
            QtCore.QCoreApplication.sendPostedEvents(None, QtCore.QEvent.DeferredDelete)
            rt.close()
            app.processEvents()
            QtCore.QCoreApplication.sendPostedEvents(None, QtCore.QEvent.DeferredDelete)

        def select(index):
            source = datasets[index].source_id
            menu = dialog._source_menu()
            next(action for action in menu.actions() if action.data() == source).trigger()
            assert dialog.selected_sources() == [source]

        def assert_empty():
            dialog.refresh_all()
            assert dialog.selected_sources() == []
            assert rt.selected_sources(sid) == []
            assert not any(rt.can_access_source(dialog.controller.session, s.source_id) for s in datasets)

        def wait():
            deadline=time.monotonic()+12
            while time.monotonic()<deadline:
                app.processEvents()
                dialog.controller.tick()
                if dialog.controller.state in ("idle","error"):
                    break
                time.sleep(.005)
            assert dialog.controller.state=="idle",dialog.controller.state

        rt,dialog=start()
        records=[]
        try:
            existing(rt.projects, pid=pid, name="测试交接工程")
            for i in range(rounds):
                dialog._sync_projects(force=True)
                assert dialog._open_project_new_session(pid)
                session=dialog.controller.session
                sid=session.id
                rt.config.set_active(a.id)
                token=f"LOCAL-A-{i}-private"
                other=f"B-only-approved-{i}"
                assert dialog.send_message(f"先只做漂移校正预览。{token} secret-address@example.org").get("ok")
                wait()
                assert token in in_a[-1]
                # A second conversation must never receive the first task's cards or history.
                separate=dialog.new_session()
                assert dialog.send_message("另一个对话只检查坏点 SIDE-TASK").get("ok")
                wait()
                assert token not in in_a[-1]
                assert dialog._select_session(sid)
                # Model history includes synthetic canaries for old tool output and source text.
                session.messages.extend([
                    {"role":"assistant","content":"","tool_calls":[{"id":"oldcall","type":"function",
                     "function":{"name":"read_project_file","arguments":'{"path":"private-code.py"}'}}]},
                    {"role":"tool","tool_call_id":"oldcall","content":"TOOL-CANARY IMAGE-CANARY"},
                    {"role":"assistant","content":"OLD-ANSWER"}])
                rt.sessions_store.save(session)
                finish()
                rt,dialog=start(sid)
                select(0)
                rt.config.set_active(b.id)
                seen=len(in_b)
                inspected=[]
                def cancel(d):
                    inspected.append(d.findChild(QtWidgets.QPlainTextEdit).toPlainText())
                    return QtWidgets.QDialog.Rejected
                with patch.object(QtWidgets.QDialog,"exec_",cancel):
                    result=dialog.send_message("继续")
                assert result.get("error_code")=="cancelled",result.get("error_code")
                assert len(in_b)==seen and inspected and "secret-address@" not in inspected[-1]
                assert dialog.selected_sources() == [datasets[0].source_id]
                def review(d):
                    editor=d.findChild(QtWidgets.QPlainTextEdit)
                    editor.setPlainText("只做预览，不要写入。"+other)
                    return QtWidgets.QDialog.Accepted
                with patch.object(QtWidgets.QDialog,"exec_",review):
                    assert dialog.send_message("继续").get("ok")
                wait()
                assert len(in_b)==seen+1 and other in in_b[-1]
                assert not any(x in in_b[-1] for x in (token,"private-code.py","TOOL-CANARY","SIDE-TASK",
                                                        "IMAGE-CANARY","OLD-ANSWER","secret-address@",pid,
                                                        "SOURCE-CANARY-1",datasets[0].source_id))
                assert_empty()
                select(1)
                # The original source grant is gone and the old project changed while away.
                manifest = rt.projects.project_dir(pid) / "plugin.json"
                data = json.loads(manifest.read_text("utf8"))
                data["version"] = f"0.1.{i+1}"
                revised = json.dumps(data, ensure_ascii=False)
                manifest.write_text(revised, "utf8")
                rt.config.set_active(a.id)
                assert dialog.send_message("回到原来的预览。").get("ok")
                wait()
                assert token in in_a[-1] and other not in in_a[-1] and "SIDE-TASK" not in in_a[-1]
                assert_empty()
                assert dialog.controller.session.project_id == pid
                assert manifest.read_text("utf8") == revised
                assert "SOURCE-CANARY-2" not in in_a[-1]
                records.append({"cycle":i+1,"cancel_requests":0,"reviewed_requests":len(in_b)-seen,
                                "restored":True,"no_cross_recipient_canaries":True,
                                "selection_cleared_both_ways": True, "version": data["version"]})
                save(out/"handoff.json",records)
                dialog.delete_session(separate.id)
                dialog.delete_session(sid)
            return {"cycles":len(records),"received_a":len(in_a),"received_b":len(in_b)}
        finally:
            finish()


def main():
    from tests.support.environment import isolate_runtime
    isolate_runtime()
    from PyQt5.QtWidgets import QApplication
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output",required=True,type=Path)
    parser.add_argument("--cycles",type=int,default=1)
    args=parser.parse_args()
    out=args.output.resolve()
    if not out.is_relative_to(Path(".local/outputs").resolve()):
        parser.error("Select a new local evidence directory")
    out.mkdir(parents=True,exist_ok=False)
    app=QApplication.instance() or QApplication([])
    with TemporaryDirectory() as d:
        root=Path(d)
        result=boundary(root/"boundary")
        save(out/"storage.json",result)
        print(result,flush=True)
        result=exercise_handoff(app,root/"profiles",args.cycles,out)
        print(result,flush=True)
        save(out/"local.json",result)


if __name__=="__main__":
    main()
