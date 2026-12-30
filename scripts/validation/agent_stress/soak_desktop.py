"""One controlled Windows panel close on a new, non-interactive test desktop.

Neither process opens, enumerates, nor switches the input desktop. The child
checks its own desktop identity before importing Qt or starting any host code.
"""
from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor
from contextlib import redirect_stderr, redirect_stdout
import ctypes as c
from ctypes import wintypes as w
import faulthandler
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
from unittest.mock import patch
import uuid


class Startup(c.Structure):
    _fields_ = [
        ("cb",w.DWORD), ("reserved",w.LPWSTR), ("desktop",w.LPWSTR), ("title",w.LPWSTR),
        ("position_and_size",w.DWORD*7), ("flags",w.DWORD), ("show",w.WORD), ("pad",w.WORD),
        ("reserved_bytes",c.c_void_p), ("stdin",w.HANDLE), ("stdout",w.HANDLE), ("stderr",w.HANDLE)]


class Child(c.Structure):
    _fields_ = [("process",w.HANDLE),("thread",w.HANDLE),("pid",w.DWORD),("tid",w.DWORD)]


def api(lib,name,restype,*argtypes):
    fn=getattr(lib,name)
    fn.restype=restype
    fn.argtypes=argtypes
    return fn


def require(ok):
    if not ok:
        raise c.WinError(c.get_last_error())
    return ok


def verify_child(user, kernel, expected):
    if not re.fullmatch(r"BandScopeTrial_[0-9a-f]{32}",expected):
        raise ValueError("Unexpected private desktop name")
    tid=api(kernel,"GetCurrentThreadId",w.DWORD)()
    handle=require(api(user,"GetThreadDesktop",w.HANDLE,w.DWORD)(tid))
    buf=c.create_unicode_buffer(96)
    size=w.DWORD()
    read=api(user,"GetUserObjectInformationW",w.BOOL,w.HANDLE,w.INT,c.c_void_p,w.DWORD,c.POINTER(w.DWORD))
    require(read(handle,2,buf,c.sizeof(buf),c.byref(size)))  # UOI_NAME
    if buf.value!=expected:
        raise RuntimeError("Refusing to create any UI outside the new test desktop")


def run_child(folder,user,kernel,name):
    verify_child(user,kernel,name)
    with (folder/"child.log").open("x",encoding="utf8") as log, redirect_stdout(log), redirect_stderr(log):
        faulthandler.enable(file=log)
        faulthandler.dump_traceback_later(150,file=log,exit=True)
        try:
            from . import soak
            from .soak_windows import WindowProbe
            check=WindowProbe.check
            def typed_probe(probe,widget):
                before=dict(probe.results)
                check(probe,widget)
                for key in ("native_handles","visible","foreground"):
                    if probe.results[key]>before[key]:
                        counters=probe.results.setdefault(key+"_classes",{})
                        kind=type(widget).__name__
                        counters[kind]=counters.get(kind,0)+1
            args=["soak","--cold","--hidden-windows","--first","119","--rounds","1",
                  "--seed","2786431","--period","30","--continuous","--out",str(folder/"slot")]
            with patch.object(WindowProbe,"check",typed_probe),patch.object(sys,"argv",args):
                soak.main()
            verify_child(user,kernel,name)
        except BaseException:
            import traceback
            traceback.print_exc(file=log)
            raise
        finally:
            faulthandler.cancel_dump_traceback_later()
            faulthandler.disable()


def run_isolated(folder,user,kernel):
    folder.mkdir(parents=True,exist_ok=False)
    name="BandScopeTrial_"+uuid.uuid4().hex
    create=api(user,"CreateDesktopW",w.HANDLE,w.LPCWSTR,w.LPCWSTR,c.c_void_p,w.DWORD,w.DWORD,c.c_void_p)
    close=api(user,"CloseDesktop",w.BOOL,w.HANDLE)
    # A short-lived creator thread has no UI of its own. The requested
    # rights are read/write desktop objects, create windows and create menus.
    # Neither switching nor hooks are requested.
    with ThreadPoolExecutor(max_workers=1) as worker:
        desk=worker.submit(lambda:require(create(name,None,None,0,0x87,None))).result()
    report={"created":True,"released":False}
    try:
        command=c.create_unicode_buffer(subprocess.list2cmdline([
            sys.executable,"-u","-m","scripts.validation.agent_stress.soak_desktop",
            "--out",str(folder),"--child",name]))
        startup=Startup(cb=c.sizeof(Startup),desktop=name,flags=1,show=0)
        child=Child()
        launch=api(kernel,"CreateProcessW",w.BOOL,w.LPCWSTR,w.LPWSTR,c.c_void_p,c.c_void_p,w.BOOL,
                   w.DWORD,c.c_void_p,w.LPCWSTR,c.POINTER(Startup),c.POINTER(Child))
        require(launch(sys.executable,command,None,None,False,subprocess.CREATE_NO_WINDOW,None,None,
                       c.byref(startup),c.byref(child)))
        release=api(kernel,"CloseHandle",w.BOOL,w.HANDLE)
        try:
            report["pid"]=child.pid
            wait=api(kernel,"WaitForSingleObject",w.DWORD,w.HANDLE,w.DWORD)
            if wait(child.process,0xffffffff)!=0:
                raise RuntimeError("Cannot observe isolated child exit")
            result=w.DWORD()
            require(api(kernel,"GetExitCodeProcess",w.BOOL,w.HANDLE,c.POINTER(w.DWORD))(
                child.process,c.byref(result)))
            report["exit"]=result.value
            if result.value:
                raise RuntimeError("Isolated test stopped. Inspect the child log.")
            report["desktop_identity_verified"]=True
            summary=json.loads((folder/"slot/validation.json").read_text(encoding="utf8"))
            report["verified"]=(summary["assessment"]=="host_replay_verified"
                                and summary["counts"].get("native panel closes")==1)
            if not report["verified"]:
                raise RuntimeError("The native panel close is incomplete")
        finally:
            release(child.thread)
            release(child.process)
    finally:
        report["released"]=bool(close(desk))
        (folder/"desktop.json").write_text(json.dumps(report,indent=2),encoding="utf8")
        print(report,flush=True)
        if not report["released"]:
            raise RuntimeError("New desktop handle was not released")


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out",type=Path,required=True)
    parser.add_argument("--child",help=argparse.SUPPRESS)
    args=parser.parse_args()
    temp=Path(tempfile.gettempdir()).resolve()
    out=args.out.resolve()
    if (sys.platform!="win32" or os.environ.get("X10_NATIVE")!="yes"
            or os.environ.get("QT_QPA_PLATFORM")!="windows"
            or temp.parent!=Path(".local/outputs").resolve() or not temp.name.startswith("x10-temp-")
            or any(Path(os.environ[k]).resolve()!=temp for k in ("TMP","TEMP","TMPDIR"))
            or out.parent!=Path(".local/outputs/agent-x10/soak").resolve()):
        parser.error("Use the isolated native validation queue")
    user,kernel=(c.WinDLL(n,use_last_error=True) for n in ("user32","kernel32"))
    if args.child:
        run_child(out,user,kernel,args.child)
    else:
        run_isolated(out,user,kernel)


if __name__=="__main__":
    main()
