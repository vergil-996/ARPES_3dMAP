"""Crash-boundary snapshots from an actual export dialog, re-opened in a fresh kernel."""
from __future__ import annotations

from contextlib import contextmanager
import os
from pathlib import Path
import argparse
import tempfile
from types import SimpleNamespace
from unittest.mock import patch

from .delivery import synthetic_pages, save
from .delivery_replay import _call, chat


@contextmanager
def host(app, root, profile=None):
    from bandscope.kernel.lifecycle import KernelRuntime
    from bandscope.builtin.agent.credentials import Provider
    from PyQt5.QtCore import QCoreApplication, QEvent
    kernel=KernelRuntime(data_root=root,load_external_plugins=False)
    try:
        assert kernel.boot().healthy
        rt=kernel.active_instance("builtin.agent").plugin.runtime
        rt.set_provider_store(SimpleNamespace(list=lambda:([],None),get=lambda key:None))
        rt.config.model_fetcher=lambda *a:[]
        rt.config.set_unsaved(profile or Provider("0"*16,"offline","http://localhost","fixture",""))
        panel=rt.open_panel(animate=False)
        app.processEvents()
        try:
            yield rt,panel,kernel
        finally:
            rt.close_panel()
            panel.deleteLater()
            QCoreApplication.sendPostedEvents(None,QEvent.DeferredDelete)
    finally:
        kernel.shutdown()
        app.processEvents()
        QCoreApplication.sendPostedEvents(None,QEvent.DeferredDelete)


def run(app, root, stage):
    """Copy only the last committed session bytes. Never synthesize a success receipt."""
    folder=root/"original"
    folder.mkdir()
    replacement=root/"new-directory"
    replacement.mkdir()
    first=folder/"样品 01.csv"
    second=folder/"样品 02.csv"
    captured=None
    fail=False
    failed_saves=0
    with host(app,root/"live") as (rt,panel,kernel):
        source,pages=synthetic_pages(kernel,root,2)
        operations=[[_call("export_1d",dict(page_id=pid,filename=dest.name,fmt="csv",
                                            request_id=f"deliver-{index}"))]
                    for index,(pid,dest) in enumerate(zip(pages,(first,second)))]
        service=kernel.active_instance("builtin.export").plugin.service
        dispatch=service.export_page
        replace=os.replace
        with chat(app,rt,panel,source,next(iter(pages)),operations) as c:
            sid=c.session.id
            path=rt.sessions_store.root/(sid+".json")
            c.approve()
            c.pick(folder)
            c.wait("waiting_permission")
            assert first.is_file() and not second.exists()
            approved=c.ctrl._held_call["card_id"]
            def broken_replace(src,dest):
                nonlocal failed_saves
                if fail and Path(dest)==path:
                    failed_saves+=1
                    raise OSError("模拟会话原子保存失败")
                return replace(src,dest)

            def dispatch_once(*a,**kw):
                nonlocal fail
                result=dispatch(*a,**kw)
                assert second.is_file()
                fail=True
                return result
            if stage=="after-export":
                with patch.object(os,"replace",broken_replace),patch.object(service,"export_page",dispatch_once):
                    c.approve()
                    c.wait("idle")
                    panel.refresh_all()
                    assert failed_saves and not panel.save_warning.isHidden()
                    captured=path.read_bytes()
            elif stage=="pending":
                captured=path.read_bytes()
            elif stage=="after-stop":
                panel.stop_current()
                app.processEvents()
                captured=path.read_bytes()
            else:
                raise ValueError(stage)
        snapshot=folder/"frozen"
        snapshot.write_bytes(captured)
    # The new directory has a byte-identical file, not the original delivery.
    (replacement/first.name).write_bytes(first.read_bytes())
    old_bytes={f:f.read_bytes() for f in (first,second,replacement/first.name) if f.exists()}
    with host(app,root/"restart") as (rt,panel,kernel):
        rt.sessions_store.root.mkdir(parents=True,exist_ok=True)
        saved_path=rt.sessions_store.root/(sid+".json")
        saved_path.write_bytes(snapshot.read_bytes())
        session=rt.sessions_store.load(sid)
        assert session is not None
        panel.refresh_sessions()
        assert panel._select_session(sid)
        ctrl=panel.controller
        requests=[]
        def unexpected(*args,**kw):
            requests.append(1)
            raise AssertionError("No automatic replay across restart")
        ctrl.transport=unexpected
        assert panel.set_directory(replacement)["ok"]
        app.processEvents()
        result={"stage":stage,"failed_saves":failed_saves,"first":first.is_file(),"second":second.is_file(),
                "stale_approval_accepted":bool(ctrl.approve_permission(approved).get("ok"))}
        assert not result["stale_approval_accepted"]
        if stage=="after-stop":
            assert not ctrl._restorable_pending
        else:
            resume=ctrl.restore_continue()
            result["resume"]=resume.get("error_code") or resume.get("handled")
            result["differences"]=ctrl._restore_differences
            assert any("目录已变化" in difference for difference in ctrl._restore_differences),result
            from PyQt5.QtWidgets import QFileDialog
            from bandscope.builtin.agent import export_history
            prior = export_history.prior_exports(ctrl.session, ctrl.task.id)
            assert len(prior)==1 and len(export_history.verify(folder,prior))==1
            result["previous_verified"] = len(prior)
            for picked in ("", str(replacement)):
                with patch.object(QFileDialog,"getExistingDirectory",return_value=picked):
                    checked = panel._dispatch("choice_action",resume["card_id"],{"option":"verify_exports"})
                assert not checked["ok"] and ctrl.cards[resume["card_id"]]["status"]=="open"
                assert rt.export_dir==replacement
            result["wrong_folder_and_cancel_rejected"] = True
            if stage=="after-export":
                assert any(e.get("code")=="write_unknown_history" for e in ctrl.session.entries)
                result["unverified"]=True
        app.processEvents()
        assert not requests and not (replacement/second.name).exists()
        assert all(f.read_bytes()==old for f,old in old_bytes.items())
        assert second.exists()==(stage=="after-export")
        result["auto_replays"]=len(requests)
        return result


def main():
    from tests.support.environment import isolate_runtime
    isolate_runtime()
    from PyQt5.QtWidgets import QApplication
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output",required=True,type=Path)
    opts=parser.parse_args()
    directory=opts.output.resolve()
    if not directory.is_relative_to(Path(".local/outputs").resolve()):
        parser.error("Use an isolated output directory")
    directory.mkdir(parents=True)
    app=QApplication.instance() or QApplication([])
    rows=[]
    for case in ("after-export","pending","after-stop"):
        with tempfile.TemporaryDirectory() as d:
            rows.append(run(app,Path(d),case))
            save(directory/"restart.json",rows)
            print(rows[-1],flush=True)


if __name__=="__main__":
    main()
