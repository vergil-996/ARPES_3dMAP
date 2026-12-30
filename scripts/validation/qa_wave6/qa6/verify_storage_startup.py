"""Verify the Windows frozen program's no-argument defaults on a disposable copy.

Run from the repository via python -m scripts.validation.qa_wave6.qa6.verify_storage_startup
--exe ... --out-dir ... with the usual per-run temporary environment. Does not install
or uninstall software. The probe owns the child, its isolated desktop and all test data.
"""
from __future__ import annotations

import argparse
import ctypes
from ctypes import wintypes
import hashlib
import json
import os
from pathlib import Path
import shutil
import tempfile
import time
import uuid
from contextlib import contextmanager


class StartupInfo(ctypes.Structure):
    _fields_ = [("cb", wintypes.DWORD), ("reserved", wintypes.LPWSTR),
                ("desktop", wintypes.LPWSTR), ("title", wintypes.LPWSTR),
                ("geometry_flags", wintypes.DWORD * 8), ("show", wintypes.WORD),
                ("reserved_count", wintypes.WORD), ("extra", ctypes.c_void_p),
                ("streams", wintypes.HANDLE * 3)]


class ProcessInfo(ctypes.Structure):
    _fields_ = [("process", wintypes.HANDLE), ("thread", wintypes.HANDLE),
                ("pid", wintypes.DWORD), ("tid", wintypes.DWORD)]


@contextmanager
def _launch(exe, work, name, env):
    """Explicitly select the test desktop; a child need not inherit the thread desktop."""
    from scripts.validation.qa_wave6.qa6 import native_window_probe as probe
    kernel = probe.kernel32
    startup = StartupInfo(cb=ctypes.sizeof(StartupInfo), desktop=name)
    child = ProcessInfo()
    command = ctypes.create_unicode_buffer(f'"{exe}"')
    variables = ctypes.create_unicode_buffer("".join(f"{k}={v}\0" for k, v in sorted(
        env.items(), key=lambda pair: pair[0].upper()
    )))
    if not kernel.CreateProcessW(str(exe), command, None, None, False, 0x400, variables,
                                 str(work), ctypes.byref(startup), ctypes.byref(child)):
        raise ctypes.WinError(ctypes.get_last_error())
    kernel.CloseHandle(child.thread)
    try:
        yield child
    finally:
        if probe.process_alive(child.process):
            kernel.TerminateProcess(child.process, 1)
            kernel.WaitForSingleObject(child.process, 10000)
        kernel.CloseHandle(child.process)


def _simulate_download(exe: Path, local: Path):
    """Use synthetic, non-executable bytes. The installer itself is tested separately."""
    from bandscope.app_metadata import APP_VERSION, installer_asset_name
    from bandscope.builtin.updates import downloads
    flavor = "NVIDIA" if "NVIDIA" in exe.name else "CPU"
    filename = installer_asset_name(APP_VERSION, flavor)
    old = local / "BandScope/updates" / filename
    old.parent.mkdir(parents=True, exist_ok=True)
    old.write_bytes(b"unrecorded user copy")
    task = downloads.new_task(exe.parent / "Cache/updates")
    package = task / filename
    package.write_bytes(b"test receipt only")
    digest = hashlib.sha256(package.read_bytes()).hexdigest()
    marker = downloads.record(task, {package: digest}, flavor=flavor)
    update_id = downloads.prepare_launch(package, marker)
    receipts = local / "BandScope/installation-receipts"
    receipts.mkdir(exist_ok=True)
    with exe.open("rb") as stream:
        exe_digest = hashlib.file_digest(stream, "sha256").hexdigest()
    (receipts / (update_id + ".ini")).write_text(
        f"[installed]\nid={update_id}\nversion={APP_VERSION}\nflavor={flavor}\n"
        f"directory={exe.parent}\nexecutable={exe.name}\nsource={package}\nsha256={digest}\n"
        f"executable_sha256={exe_digest}\n", encoding="utf-8-sig")
    return old, package


def run(exe: Path, output: Path) -> None:
    from scripts.validation.qa_wave6.qa6 import native_window_probe as probe

    root = Path(tempfile.gettempdir()).resolve()
    intended = Path(os.environ["TMPDIR"]).resolve()
    if (root != intended or not root.is_relative_to(Path(".local/outputs").resolve())
            or any(Path(os.environ[k]).resolve() != root for k in ("TEMP", "TMP"))):
        raise RuntimeError("请为本次验证隔离三个临时目录变量。")
    if exe.name not in ("BandScope.exe", "BandScope_NVIDIA.exe") or not (exe.parent / "_internal").is_dir():
        raise ValueError("请选择干净的冻结程序。")
    if any((exe.parent / name).exists() for name in ("UserData", "Cache")):
        raise ValueError("构建目录包含运行数据，拒绝复制或启动。")
    output.mkdir(parents=True, exist_ok=True)
    token = uuid.uuid4().hex
    user32 = probe.user32
    user32.CreateDesktopW.restype = wintypes.HANDLE
    user32.GetThreadDesktop.restype = wintypes.HANDLE
    original = user32.GetThreadDesktop(probe.kernel32.GetCurrentThreadId())
    name = "BandScopeTest" + token
    desktop = user32.CreateDesktopW(name, None, None, 0, 0x01FF, None)
    if not desktop:
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        if not user32.SetThreadDesktop(wintypes.HANDLE(desktop)):
            raise ctypes.WinError(ctypes.get_last_error())
        with tempfile.TemporaryDirectory(prefix="native-") as temp:
            work = Path(temp)
            target = work / "测试 程序"
            shutil.copytree(exe.parent, target)
            local = work / "local"
            roaming = work / "roaming"
            local.mkdir()
            roaming.mkdir()
            env = {k: v for k, v in os.environ.items() if not k.startswith("BANDSCOPE_")}
            env.update(
                LOCALAPPDATA=str(local), APPDATA=str(roaming), QT_QPA_PLATFORM="windows",
                BANDSCOPE_AGENT_CREDENTIAL_PREFIX="BandScopeTests/" + token + "/ModelAPI",
                BANDSCOPE_SMOKE="1", MPLCONFIGDIR=str(work / "mpl"), CUPY_CACHE_DIR=str(work / "cupy"),
                HTTP_PROXY="http://127.0.0.1:9", HTTPS_PROXY="http://127.0.0.1:9", NO_PROXY="",
            )
            identities = {}
            for cycle in ("fresh", "restart"):
                if cycle == "restart":
                    old, package = _simulate_download(target / exe.name, local)
                with _launch(target / exe.name, work, name, env) as process:
                    deadline = time.monotonic() + 90
                    windows = []
                    while time.monotonic() < deadline and probe.process_alive(process.process):
                        windows = probe.visible_windows_for_pid(process.pid)
                        if windows and probe.is_main_window(windows[0]):
                            break
                        time.sleep(.25)
                    else:
                        raise RuntimeError(f"主窗口未出现，窗口 {windows}")
                    time.sleep(3)
                    if cycle == "restart":
                        until = time.monotonic() + 12
                        while package.exists() and time.monotonic() < until:
                            time.sleep(.25)
                    window = windows[0]
                    probe.capture_printwindow(window["hwnd"], window["width"], window["height"],
                                              output / (cycle + ".png"))
                    user32.PostMessageW(window["hwnd"], probe.WM_CLOSE, 0, 0)
                    if (probe.kernel32.WaitForSingleObject(process.process, 40000) or
                            probe.get_exit_code(process.process) != 0):
                        raise RuntimeError("程序没有正常退出。")
                cfg = json.loads((local / "BandScopeStorage/locations.json").read_text(encoding="utf-8"))
                for kind, subdir in (("data", "UserData"), ("cache", "Cache")):
                    folder = target / subdir
                    marker = json.loads((folder / ".bandscope-root.json").read_text(encoding="utf-8"))
                    if (Path(cfg[kind]["path"]) != folder or marker["kind"] != kind or
                            cfg[kind]["key"] != marker["id"] or identities.setdefault(kind, marker["id"]) != marker["id"]):
                        raise RuntimeError("默认位置或目录身份不匹配。")
                if any((work / name).exists() for name in ("UserData", "Cache")):
                    raise RuntimeError("错误地写入了启动工作目录。")
                if cycle == "restart":
                    if package.exists() or old.read_bytes() != b"unrecorded user copy":
                        raise RuntimeError("模拟安装回执未仅回收本次下载。")
                    print("simulated receipt OK, legacy copy retained", flush=True)
                print(cycle, window["title"], "UserData + Cache OK", flush=True)
    finally:
        user32.SetThreadDesktop(wintypes.HANDLE(original))
        user32.CloseDesktop(wintypes.HANDLE(desktop))


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--exe", required=True, type=Path)
    parser.add_argument("--out-dir", required=True, type=Path)
    args = parser.parse_args()
    run(args.exe.resolve(), args.out_dir.resolve())
