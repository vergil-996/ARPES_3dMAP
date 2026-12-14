"""Fail-closed Windows prototype. Fixed synthetic input only. No user or model program accepted."""
import ctypes as c
from ctypes import wintypes as w
import json
import os
from pathlib import Path
import shutil
import socket
import subprocess
import sys
import sysconfig
import tempfile
import uuid


# Status is an exit code, with a distinct nonzero success marker to rule out a launcher exit.
PROBE = """
import sys
mode = sys.argv[1]
if mode == 'timeout':
    import time
    time.sleep(60)
    sys.exit(11)
if mode == 'memory':
    try:
        bytearray(768 * 1024 * 1024)
    except MemoryError:
        sys.exit(73)
    sys.exit(12)
if mode == 'malformed':
    sys.exit(0)  # a normal process exit with no result marker must never mean success
if mode == 'crash':
    import os
    os._exit(45)
if mode == 'loopback':
    import socket
    try:
        socket.create_connection(('127.0.0.1', int(sys.argv[3])), timeout=2).close()
    except PermissionError:
        sys.exit(73)
    except TimeoutError:
        sys.exit(19)
    except OSError:
        sys.exit(20)
    sys.exit(18)
try:
    import numpy as np
    from scipy.ndimage import gaussian_filter
except BaseException:
    sys.exit(13)
data = np.arange(25.).reshape(5,5)
data.flags.writeable = False
if not np.isclose(gaussian_filter(data, 1.).sum(), 300.):
    sys.exit(14)
try:
    open(sys.argv[2], 'rb').close()
except PermissionError:
    pass
else:
    sys.exit(15)
import subprocess
try:
    subprocess.run([sys.executable, '-I', '-c', 'pass'], check=True)
except OSError:
    pass
else:
    sys.exit(16)
import os
if 'BANDSCOPE_SYNTHETIC_SECRET' in os.environ:
    sys.exit(17)
sys.exit(73)
"""


class Limits(c.Structure):
    _fields_ = [("process_time", c.c_int64), ("job_time", c.c_int64), ("flags", w.DWORD),
                ("minimum", c.c_size_t), ("maximum", c.c_size_t), ("processes", w.DWORD),
                ("affinity", c.c_size_t), ("priority", w.DWORD), ("scheduling", w.DWORD)]


class ExtendedLimits(c.Structure):
    _fields_ = [("basic", Limits), ("io", c.c_uint64 * 6), ("process_memory", c.c_size_t),
                ("job_memory", c.c_size_t), ("peak_process", c.c_size_t), ("peak_job", c.c_size_t)]


class Capabilities(c.Structure):
    _fields_ = [("sid", c.c_void_p), ("groups", c.c_void_p), ("count", w.DWORD), ("reserved", w.DWORD)]


class Startup(c.Structure):
    _fields_ = [("size", w.DWORD), ("reserved", w.LPWSTR), ("desktop", w.LPWSTR), ("title", w.LPWSTR),
                ("fields", w.DWORD * 8), ("show", w.WORD), ("bytes", w.WORD), ("extra", c.c_void_p),
                ("stdin", w.HANDLE), ("stdout", w.HANDLE), ("stderr", w.HANDLE), ("attrs", c.c_void_p)]


class Process(c.Structure):
    _fields_ = [("handle", w.HANDLE), ("thread", w.HANDLE), ("pid", w.DWORD), ("tid", w.DWORD)]


def check(ok):
    if not ok:
        raise c.WinError(c.get_last_error())


def stage(root):
    """Copy just the interpreter and numeric dependencies to a disposable, read-only runtime."""
    base = Path(sys.base_prefix)
    packages = Path(sysconfig.get_paths()["purelib"])
    root.mkdir()
    for dll in base.glob("*.dll"):
        shutil.copyfile(dll, root / dll.name)
    shutil.copyfile(base / "python.exe", root / "python.exe")
    ignore = shutil.ignore_patterns("__pycache__", "test", "tests", "site-packages", "idlelib", "tkinter")
    for directory in ("Lib", "DLLs"):
        shutil.copytree(base / directory, root / directory, ignore=ignore)
    site = root / "Lib" / "site-packages"
    for name in ("numpy", "numpy.libs", "scipy", "scipy.libs"):
        shutil.copytree(packages / name, site / name, ignore=ignore)
    return root / "python.exe"


def grant_runtime(sid, directory):
    # This directory contains only fresh copies. Never change the source environment's ACL.
    text = w.LPWSTR()
    check(c.WinDLL("advapi32").ConvertSidToStringSidW(sid, c.byref(text)))
    try:
        subprocess.run([str(Path(os.environ["SystemRoot"]) / "System32" / "icacls.exe"), str(directory),
                        "/grant", f"*{text.value}:(OI)(CI)(RX)"], capture_output=True, check=True,
                       creationflags=subprocess.CREATE_NO_WINDOW)
    finally:
        c.WinDLL("kernel32").LocalFree(text)


def run(mode, sentinel, port, runtime=None):
    kernel = c.WinDLL("kernel32", use_last_error=True)
    userenv = c.WinDLL("userenv")
    create = userenv.CreateAppContainerProfile
    create.argtypes = [w.LPCWSTR, w.LPCWSTR, w.LPCWSTR, c.c_void_p, w.DWORD, c.POINTER(c.c_void_p)]
    sid = c.c_void_p()
    # A temporary profile with no capabilities, inherited handles or grant changes.
    name = "BandScope.Probe." + uuid.uuid4().hex
    status = create(name, name, name, None, 0, c.byref(sid))
    if status != 0:
        raise c.WinError(status)
    job, attrs, process = None, None, Process()
    try:
        exe = sys.executable
        if runtime is not None:
            grant_runtime(sid, runtime.parent)
            exe = str(runtime)
        kernel.CreateJobObjectW.restype = w.HANDLE
        job = w.HANDLE(kernel.CreateJobObjectW(None, None))
        check(job)
        limits = ExtendedLimits()
        limits.basic.flags = 0x2000 | 0x100 | 0x8  # kill-on-close, process memory, active process count
        limits.basic.processes = 1
        limits.process_memory = 512 * 1024**2
        check(kernel.SetInformationJobObject(job, 9, c.byref(limits), c.sizeof(limits)))
        size = c.c_size_t()
        kernel.InitializeProcThreadAttributeList(None, 2, 0, c.byref(size))
        buffer = c.create_string_buffer(size.value)
        check(kernel.InitializeProcThreadAttributeList(buffer, 2, 0, c.byref(size)))
        attrs = buffer
        caps = Capabilities(sid)
        for key, value in ((0x20009, caps), (0x2000D, job)):  # SECURITY_CAPABILITIES, JOB_LIST
            check(kernel.UpdateProcThreadAttribute(attrs, 0, key, c.byref(value), c.sizeof(value), None, None))
        startup = Startup(size=c.sizeof(Startup), attrs=c.cast(attrs, c.c_void_p))
        command = c.create_unicode_buffer(subprocess.list2cmdline(
            [exe, "-I", "-B", "-c", PROBE, mode, str(sentinel), str(port)]))
        root = os.environ["SystemRoot"]
        required = ("APPDATA", "LOCALAPPDATA", "SystemDrive", "SystemRoot", "TEMP", "TMP", "USERPROFILE")
        variables = {k: os.environ[k] for k in required}
        variables["OPENBLAS_NUM_THREADS"] = "1"
        env = c.create_unicode_buffer("".join(f"{k}={v}\0" for k, v in sorted(variables.items())))
        check(kernel.CreateProcessW(exe, command, None, None, False, 0x08080400, env, root,
                                    c.byref(startup), c.byref(process)))
        handle = w.HANDLE(process.handle)
        result = kernel.WaitForSingleObject(handle, 2000 if mode == "timeout" else 15000)
        if result == 258:
            check(kernel.TerminateJobObject(job, 50))
            check(kernel.WaitForSingleObject(handle, 5000) == 0)
            return "terminated"
        check(result == 0)
        code = w.DWORD()
        check(kernel.GetExitCodeProcess(handle, c.byref(code)))
        return code.value
    finally:
        for handle in (process.thread, process.handle):
            if handle:
                kernel.CloseHandle(w.HANDLE(handle))
        if attrs is not None:
            kernel.DeleteProcThreadAttributeList(attrs)
        if job:
            kernel.CloseHandle(job)
        c.WinDLL("advapi32").FreeSid(sid)
        status = userenv.DeleteAppContainerProfile(name)
        if status != 0:
            raise c.WinError(status)


def main():
    report = {"model_execution": "disabled", "platform": sys.platform}
    if sys.platform == "win32":
        root = Path(__file__).resolve().parents[2] / ".local" / "outputs"
        root.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(dir=root) as directory, socket.socket() as listener:
            listener.bind(("127.0.0.1", 0))
            listener.listen(1)
            port = listener.getsockname()[1]
            os.environ["BANDSCOPE_SYNTHETIC_SECRET"] = "canary"
            sentinel = Path(directory) / "synthetic.txt"
            sentinel.write_text("synthetic", encoding="ascii")
            runtime = stage(Path(directory) / "runtime") if "--staged" in sys.argv else None
            report["staged"] = runtime is not None
            for mode, expected in (("numeric", 73), ("timeout", "terminated"), ("memory", 73),
                                   ("malformed", 0), ("crash", 45), ("loopback", 73)):
                try:
                    status = run(mode, sentinel, port, runtime)
                except OSError as exc:
                    report[mode] = {"winerror": getattr(exc, "winerror", None)}
                    break
                report[mode] = status
                if status != expected:
                    break
    print(json.dumps(report))
    # Local probes do not certify arbitrary networking, the credential store, or frozen builds.
    return 0 if report.get("loopback") == 73 else 1


if __name__ == "__main__":
    raise SystemExit(main())
