"""Windows AppContainer launcher for generated algorithm code. No Qt, no model input.

The host stages a private copy of the interpreter and its numeric dependencies, grants
the temporary AppContainer read and execute on that copy only, and runs one child
process inside a Job Object with a memory limit, a process limit and a deadline.
Nothing here decides whether a result is acceptable; see worker_output.
"""
from __future__ import annotations

import ctypes as c
from ctypes import wintypes as w
import os
import shutil
import subprocess
import sys
import sysconfig
import uuid
from pathlib import Path

PROCESS_MEMORY = 512 * 1024 ** 2
TERMINATED = 50
PROFILE_PREFIX = "BandScope.Algorithm."
STAGED_PACKAGES = ("numpy", "numpy.libs", "scipy", "scipy.libs")
ENVIRONMENT_KEYS = ("APPDATA", "LOCALAPPDATA", "SystemDrive", "SystemRoot", "TEMP", "TMP", "USERPROFILE")
IGNORED = shutil.ignore_patterns("__pycache__", "test", "tests", "site-packages", "idlelib", "tkinter")
# CREATE_UNICODE_ENVIRONMENT | EXTENDED_STARTUPINFO_PRESENT | CREATE_NO_WINDOW
CREATE_FLAGS = 0x08080400
# PROC_THREAD_ATTRIBUTE_SECURITY_CAPABILITIES, PROC_THREAD_ATTRIBUTE_JOB_LIST
ATTRIBUTE_CAPABILITIES = 0x20009
ATTRIBUTE_JOB = 0x2000D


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
    """STARTUPINFOEXW: the attribute list pointer follows the three standard handles."""
    _fields_ = [("size", w.DWORD), ("reserved", w.LPWSTR), ("desktop", w.LPWSTR), ("title", w.LPWSTR),
                ("fields", w.DWORD * 8), ("show", w.WORD), ("bytes", w.WORD), ("extra", c.c_void_p),
                ("stdin", w.HANDLE), ("stdout", w.HANDLE), ("stderr", w.HANDLE), ("attrs", c.c_void_p)]


class Process(c.Structure):
    _fields_ = [("handle", w.HANDLE), ("thread", w.HANDLE), ("pid", w.DWORD), ("tid", w.DWORD)]


def available() -> bool:
    return sys.platform == "win32"


def check(ok):
    if not ok:
        raise c.WinError(c.get_last_error())


def kernel():
    return c.WinDLL("kernel32", use_last_error=True)


def sid_string(sid) -> str:
    library = c.WinDLL("advapi32", use_last_error=True)
    library.ConvertSidToStringSidW.argtypes = [c.c_void_p, c.POINTER(w.LPWSTR)]
    library.ConvertSidToStringSidW.restype = w.BOOL
    text = w.LPWSTR()
    check(library.ConvertSidToStringSidW(sid, c.byref(text)))
    try:
        return text.value
    finally:
        kernel().LocalFree(c.cast(text, c.c_void_p))


def icacls(directory, *arguments) -> None:
    subprocess.run(
        [str(Path(os.environ["SystemRoot"]) / "System32" / "icacls.exe"), str(directory), *arguments],
        capture_output=True, check=True, creationflags=subprocess.CREATE_NO_WINDOW)


def grant(sid, directory, rights) -> None:
    """Give the temporary container exactly these rights on a directory it must reach."""
    icacls(directory, "/grant", "*" + sid_string(sid) + ":" + rights)


def grant_runtime(sid, directory) -> None:
    """Read and execute on the staged copy only; the source environment is never touched."""
    grant(sid, directory, "(OI)(CI)(RX)")


def lower_integrity(directory) -> None:
    """AppContainer tokens run at low integrity, so a medium directory stays read-only."""
    icacls(directory, "/setintegritylevel", "(OI)(CI)L")


def stage_runtime(root) -> Path:
    """Copy just the interpreter and its numeric dependencies to a disposable runtime."""
    base = Path(sys.base_prefix)
    packages = Path(sysconfig.get_paths()["purelib"])
    root.mkdir(parents=True)
    for dll in base.glob("*.dll"):
        shutil.copyfile(dll, root / dll.name)
    shutil.copyfile(base / "python.exe", root / "python.exe")
    for directory in ("Lib", "DLLs"):
        shutil.copytree(base / directory, root / directory, ignore=IGNORED)
    site = root / "Lib" / "site-packages"
    for name in STAGED_PACKAGES:
        shutil.copytree(packages / name, site / name, ignore=IGNORED)
    return root / "python.exe"


class Sandbox:
    """One temporary AppContainer profile plus one Job Object for every run."""

    def __init__(self, executable, prefix=PROFILE_PREFIX):
        self.kernel = kernel()
        self.userenv = c.WinDLL("userenv", use_last_error=True)
        self.userenv.CreateAppContainerProfile.argtypes = [
            w.LPCWSTR, w.LPCWSTR, w.LPCWSTR, c.c_void_p, w.DWORD, c.POINTER(c.c_void_p)]
        self.userenv.CreateAppContainerProfile.restype = c.c_long
        self.userenv.DeleteAppContainerProfile.argtypes = [w.LPCWSTR]
        self.name = str(prefix) + uuid.uuid4().hex
        sid = c.c_void_p()
        status = self.userenv.CreateAppContainerProfile(self.name, self.name, self.name, None, 0,
                                                        c.byref(sid))
        if status != 0:
            raise c.WinError(status)
        self.sid = sid
        self.job = None
        try:
            self.executable = Path(executable)
            self.kernel.CreateJobObjectW.restype = w.HANDLE
            self.job = w.HANDLE(self.kernel.CreateJobObjectW(None, None))
            check(self.job)
            limits = ExtendedLimits()
            limits.basic.flags = 0x2000 | 0x100 | 0x8  # kill-on-close, memory, process count
            limits.basic.processes = 1
            limits.process_memory = PROCESS_MEMORY
            check(self.kernel.SetInformationJobObject(self.job, 9, c.byref(limits), c.sizeof(limits)))
            variables = {key: os.environ[key] for key in ENVIRONMENT_KEYS if key in os.environ}
            variables["OPENBLAS_NUM_THREADS"] = "1"
            self.environment = c.create_unicode_buffer(
                "".join(f"{key}={value}\0" for key, value in sorted(variables.items())))
        except BaseException:  # never leave a temporary profile or job behind
            if self.job:
                self.kernel.CloseHandle(self.job)
            self.userenv.DeleteAppContainerProfile(self.name)
            c.WinDLL("advapi32").FreeSid(sid)
            raise

    def start(self, program, arguments, cwd):
        """Start program inside the container and the job; returns (pid, process handle)."""
        executable = str(self.executable)
        size = c.c_size_t()
        self.kernel.InitializeProcThreadAttributeList(None, 2, 0, c.byref(size))
        buffer = c.create_string_buffer(size.value)
        check(self.kernel.InitializeProcThreadAttributeList(buffer, 2, 0, c.byref(size)))
        try:
            capabilities = Capabilities(self.sid)
            for key, value in ((ATTRIBUTE_CAPABILITIES, capabilities), (ATTRIBUTE_JOB, self.job)):
                check(self.kernel.UpdateProcThreadAttribute(buffer, 0, key, c.byref(value),
                                                            c.sizeof(value), None, None))
            startup = Startup(size=c.sizeof(Startup), attrs=c.cast(buffer, c.c_void_p))
            command = c.create_unicode_buffer(subprocess.list2cmdline(
                [executable, "-I", "-B", "-c", program] + [str(item) for item in arguments]))
            process = Process()
            check(self.kernel.CreateProcessW(executable, command, None, None, False, CREATE_FLAGS,
                                             self.environment, os.environ["SystemRoot"],
                                             c.byref(startup), c.byref(process)))
        finally:
            self.kernel.DeleteProcThreadAttributeList(buffer)
        self.kernel.CloseHandle(w.HANDLE(process.thread))
        return int(process.pid), process.handle

    def exit_code(self, handle) -> int:
        code = w.DWORD()
        check(self.kernel.GetExitCodeProcess(w.HANDLE(handle), c.byref(code)))
        return int(code.value)

    def close_process(self, handle) -> None:
        self.kernel.CloseHandle(w.HANDLE(handle))

    def terminate(self) -> None:
        check(self.kernel.TerminateJobObject(self.job, TERMINATED))

    def wait(self, handle, milliseconds, *, terminate_on_deadline=True):
        """Wait for one run; a deadline terminates the whole job and reports it."""
        status = self.kernel.WaitForSingleObject(w.HANDLE(handle), milliseconds)
        if status == 258:
            if not terminate_on_deadline:
                return {"state": "running"}
            self.terminate()
            check(self.kernel.WaitForSingleObject(w.HANDLE(handle), 5000) == 0)
            result = {"state": "terminated", "exit_code": self.exit_code(handle)}
        else:
            check(status == 0)
            result = {"state": "exited", "exit_code": self.exit_code(handle)}
        self.close_process(handle)
        return result

    def close(self) -> int:
        """Release the job and delete the temporary profile; safe to call more than once."""
        job, self.job = self.job, None
        if job:
            self.kernel.CloseHandle(job)
        status = int(self.userenv.DeleteAppContainerProfile(self.name)) if self.sid else 0
        if self.sid:
            c.WinDLL("advapi32").FreeSid(self.sid)
        self.sid = None
        return status
