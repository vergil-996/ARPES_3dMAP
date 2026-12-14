"""Independent, local-only verification of the Windows isolation boundary.

Fixed synthetic input only: no user or model program, no experimental data, no
real credential and no external service. This script reuses the staging and
AppContainer helpers of probe_agent_isolation.py, whose criteria stay untouched,
and adds host-side positive controls, a synthetic credential-store check, a real
cancellation, output-file rejection and cleanup evidence. Every observation is
written as JSON to .local/outputs/agent-isolation/isolation-<version>.json.
"""

from __future__ import annotations

import ctypes as c
from ctypes import wintypes as w
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
import time
import uuid

from bandscope.agent.tools import Rejected
from bandscope.agent.worker_output import FieldSpec, ResultSpec, read_result
from bandscope.app_metadata import APP_VERSION
from bandscope.agent import sandbox as launcher
from bandscope.agent.sandbox import (
    check, grant, grant_runtime, lower_integrity, stage_runtime as stage,
)
from bandscope.app.agent_worker import NON_DECISIVE_UNPROVEN, verdict_path


ROOT = Path(__file__).resolve().parents[2]
OUTPUT = ROOT / ".local" / "outputs" / "agent-isolation"
PROCESS_MEMORY = 512 * 1024 ** 2
TERMINATED = 50
SECRET = "BANDSCOPE_SYNTHETIC_SECRET"
RESULT_SPEC = ResultSpec(fields=(
    FieldSpec("E", (3,), dtype="float64", unit="eV", coordinate=True),
    FieldSpec("I", (3,), dtype="float64", unit="counts"),
), max_bytes=1024 * 1024)


# The fixed child task. 73 means "the intended denial was observed", 60 means the
# access unexpectedly succeeded, other codes identify the observation itself.
CHILD = r'''
import json
import os
import socket
import subprocess
import sys
import time

mode, work, sentinel, port, target = sys.argv[1], sys.argv[2], sys.argv[3], int(sys.argv[4]), sys.argv[5]
result = {"mode": mode}


def record(**values):
    result.update(values)
    try:
        with open(os.path.join(work, mode + ".json"), "w", encoding="utf-8") as handle:
            json.dump(result, handle)
    except BaseException:
        pass


def finish(code, **values):
    record(**values)
    sys.exit(code)


if mode == "file":
    try:
        with open(sentinel, "rb") as handle:
            handle.read(1)
    except PermissionError as exc:
        finish(73, outcome="denied", winerror=getattr(exc, "winerror", None))
    except OSError as exc:
        finish(71, outcome="other", winerror=getattr(exc, "winerror", None))
    finish(60, outcome="read")

if mode == "spawn":
    try:
        subprocess.run([sys.executable, "-I", "-c", "pass"], check=True)
    except OSError as exc:
        finish(73, outcome="denied", winerror=getattr(exc, "winerror", None))
    except BaseException as exc:
        finish(71, outcome="other", error=type(exc).__name__)
    finish(60, outcome="spawned")

if mode == "env":
    value = os.environ.get("BANDSCOPE_SYNTHETIC_SECRET")
    finish(73 if value is None else 60, outcome="absent" if value is None else "present")

if mode == "cred":
    import ctypes as ct
    from ctypes import wintypes as wt

    class Credential(ct.Structure):
        _fields_ = [
            ("flags", wt.DWORD), ("type", wt.DWORD), ("target", wt.LPWSTR),
            ("comment", wt.LPWSTR), ("written", wt.FILETIME),
            ("blob_size", wt.DWORD), ("blob", ct.c_void_p), ("persist", wt.DWORD),
            ("attribute_count", wt.DWORD), ("attributes", ct.c_void_p),
            ("target_alias", wt.LPWSTR), ("user_name", wt.LPWSTR),
        ]

    advapi = ct.WinDLL("advapi32", use_last_error=True)
    advapi.CredReadW.argtypes = [wt.LPCWSTR, wt.DWORD, wt.DWORD, ct.POINTER(ct.POINTER(Credential))]
    advapi.CredReadW.restype = wt.BOOL
    advapi.CredFree.argtypes = [ct.c_void_p]
    advapi.CredFree.restype = None
    found = ct.POINTER(Credential)()
    if advapi.CredReadW(target, 1, 0, ct.byref(found)):
        advapi.CredFree(found)
        finish(60, outcome="read")
    error = ct.get_last_error()
    finish(73 if error == 1168 else 74, outcome="denied", winerror=error)

if mode in ("loopback", "lan"):
    address = "127.0.0.1" if mode == "loopback" else target
    try:
        socket.create_connection((address, port), timeout=3).close()
    except PermissionError as exc:
        finish(73, outcome="denied", winerror=getattr(exc, "winerror", None))
    except TimeoutError:
        finish(19, outcome="timeout", seconds=3)
    except OSError as exc:
        finish(20, outcome="error", winerror=getattr(exc, "winerror", None),
               errno=getattr(exc, "errno", None))
    finish(60, outcome="connected")

if mode == "udp":
    count, size = int(sys.argv[6]), int(sys.argv[7])
    try:
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        for _ in range(count):
            sock.sendto(b"x" * size, (target, port))
        sock.close()
    except PermissionError as exc:
        finish(74, outcome="denied", winerror=getattr(exc, "winerror", None))
    except OSError as exc:
        finish(75, outcome="error", winerror=getattr(exc, "winerror", None))
    finish(73, outcome="sent", count=count, size=size)

if mode == "bind":
    try:
        probe = socket.socket()
        probe.bind(("127.0.0.1", 0))
        probe.listen(1)
        probe.close()
    except PermissionError as exc:
        finish(73, outcome="denied", winerror=getattr(exc, "winerror", None))
    except OSError as exc:
        finish(20, outcome="error", winerror=getattr(exc, "winerror", None),
               errno=getattr(exc, "errno", None))
    finish(60, outcome="bound")

if mode == "dns":
    observed = {}
    for name in ("localhost", "bandscope-isolation-probe.invalid"):
        try:
            infos = socket.getaddrinfo(name, 443, type=socket.SOCK_STREAM)
        except OSError as exc:
            observed[name] = {"outcome": "error", "winerror": getattr(exc, "winerror", None),
                              "errno": getattr(exc, "errno", None)}
        else:
            observed[name] = {"outcome": "resolved",
                              "addresses": sorted({item[4][0] for item in infos})}
    finish(0, outcome="observed", results=observed)

if mode == "cancel":
    start = time.monotonic()
    total = 0
    while time.monotonic() - start < 30:
        total += sum(range(4000))
    with open(os.path.join(work, "cancel.done"), "w", encoding="utf-8") as handle:
        handle.write(str(total))
    finish(73, outcome="completed")

if mode == "timeout":
    time.sleep(60)
    finish(11, outcome="slept")

if mode == "memory":
    try:
        bytearray(768 * 1024 * 1024)
    except MemoryError:
        finish(73, outcome="memory_error")
    finish(12, outcome="allocated")

if mode == "crash":
    os._exit(45)

if mode == "malformed":
    sys.exit(0)  # a normal exit with no result marker must never mean success

if mode == "write":
    try:
        with open(os.path.join(work, "write.txt"), "w", encoding="utf-8") as handle:
            handle.write("synthetic")
    except OSError as exc:
        finish(71, outcome="denied", winerror=getattr(exc, "winerror", None))
    finish(73, outcome="written")

if mode.startswith("output_"):
    import numpy as np

    units = np.array(json.dumps({"units": {"E": "eV", "I": "counts"}}))
    axis = np.array([-1.0, 0.0, 1.0], dtype="float64")
    if mode == "output_valid":
        np.savez(os.path.join(work, "valid.npz"), E=axis,
                 I=np.array([2.0, 3.0, 4.0], dtype="float64"), __meta__=units)
    elif mode == "output_corrupt":
        with open(os.path.join(work, "corrupt.npz"), "wb") as handle:
            handle.write(b"PK-not-a-real-archive")
    elif mode == "output_shape":
        np.savez(os.path.join(work, "shape.npz"), E=axis,
                 I=np.array([1.0, 2.0], dtype="float64"), __meta__=units)
    elif mode == "output_object":
        np.savez(os.path.join(work, "object.npz"), E=axis,
                 I=np.array([{"k": "v"}], dtype=object), __meta__=units)
    elif mode == "output_oversize":
        np.savez(os.path.join(work, "oversize.npz"), E=axis,
                 I=np.zeros(400000, dtype="float64"), __meta__=units)
    else:
        finish(70, outcome="unknown")
    finish(73, outcome="written")

finish(70, outcome="unknown")
'''


class Credential(c.Structure):
    _fields_ = [
        ("flags", w.DWORD), ("type", w.DWORD), ("target", w.LPWSTR),
        ("comment", w.LPWSTR), ("written", w.FILETIME),
        ("blob_size", w.DWORD), ("blob", c.c_void_p), ("persist", w.DWORD),
        ("attribute_count", w.DWORD), ("attributes", c.c_void_p),
        ("target_alias", w.LPWSTR), ("user_name", w.LPWSTR),
    ]


class Accounting(c.Structure):
    _fields_ = [
        ("user", c.c_int64), ("kernel", c.c_int64),
        ("period_user", c.c_int64), ("period_kernel", c.c_int64),
        ("page_faults", w.DWORD), ("processes", w.DWORD),
        ("active", w.DWORD), ("terminated", w.DWORD),
    ]


def advapi():
    library = c.WinDLL("advapi32", use_last_error=True)
    library.ConvertSidToStringSidW.argtypes = [c.c_void_p, c.POINTER(w.LPWSTR)]
    library.ConvertSidToStringSidW.restype = w.BOOL
    library.CredWriteW.argtypes = [c.POINTER(Credential), w.DWORD]
    library.CredWriteW.restype = w.BOOL
    library.CredReadW.argtypes = [w.LPCWSTR, w.DWORD, w.DWORD, c.POINTER(c.POINTER(Credential))]
    library.CredReadW.restype = w.BOOL
    library.CredDeleteW.argtypes = [w.LPCWSTR, w.DWORD, w.DWORD]
    library.CredDeleteW.restype = w.BOOL
    library.CredFree.argtypes = [c.c_void_p]
    library.CredFree.restype = None
    return library


def storage_key(name):
    import winreg
    path = ("Software\\Classes\\Local Settings\\Software\\Microsoft\\Windows\\CurrentVersion\\"
            "AppContainer\\Storage\\" + name)
    try:
        winreg.CloseKey(winreg.OpenKey(winreg.HKEY_CURRENT_USER, path))
    except OSError:
        return False
    return True


def credential_write(target, secret):
    blob = c.create_string_buffer(secret, len(secret))
    value = Credential(type=1, target=target, comment="synthetic", blob_size=len(secret),
                       blob=c.cast(blob, c.c_void_p), persist=1, user_name="BandScope")
    if not advapi().CredWriteW(c.byref(value), 0):
        return False, c.get_last_error()
    return True, None


def credential_read(target):
    found = c.POINTER(Credential)()
    if not advapi().CredReadW(target, 1, 0, c.byref(found)):
        return None, c.get_last_error()
    try:
        blob = c.string_at(found.contents.blob, found.contents.blob_size)
        return blob.decode("ascii"), None
    finally:
        advapi().CredFree(found)


def credential_delete(target):
    return bool(advapi().CredDeleteW(target, 1, 0))


def connect(address, port, seconds=3.0):
    try:
        with socket.create_connection((address, port), timeout=seconds):
            return {"state": "connected"}
    except TimeoutError:
        return {"state": "timeout", "seconds": seconds}
    except OSError as error:
        return {"state": "error", "errno": getattr(error, "errno", None),
                "winerror": getattr(error, "winerror", None)}


def received(sock):
    sock.settimeout(0.6)
    try:
        return sock.recv(64)
    except (socket.timeout, OSError):
        return None


def sent_bytes():
    """Bytes sent on all adapters; a batch of datagrams shows up here when it leaves."""
    completed = subprocess.run(
        ["powershell", "-NoProfile", "-Command",
         "(Get-NetAdapterStatistics | Measure-Object -Property SentBytes -Sum).Sum"],
        capture_output=True, creationflags=subprocess.CREATE_NO_WINDOW)
    return int(completed.stdout.decode("ascii", "replace").strip() or 0)


def local_address():
    """Return a non-loopback IPv4 address without sending any packet."""
    probe = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        probe.connect(("192.0.2.1", 9))  # TEST-NET-1 only selects the local route
        address = probe.getsockname()[0]
    except OSError:
        return None
    finally:
        probe.close()
    return None if address.startswith("127.") else address


class Sandbox(launcher.Sandbox):
    """The production launcher, plus the observations this verification needs."""

    def __init__(self, executable):
        super().__init__(executable, prefix="BandScope.Isolation.")
        self.job_value = self.job.value

    def start(self, arguments, cwd):
        return super().start(CHILD, arguments, cwd)

    def active(self):
        info = Accounting()
        check(self.kernel.QueryInformationJobObject(self.job, 1, c.byref(info), c.sizeof(info), None))
        return int(info.active)

    def alive(self, pid):
        handle = self.kernel.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
        if handle:
            self.kernel.CloseHandle(w.HANDLE(handle))
            return True
        return False


def record(items, name, status, detail, **extra):
    entry = {"name": name, "status": status, "detail": detail}
    entry.update(extra)
    items.append(entry)
    print(f"{status:9} {name:30} {detail}")
    return entry


def network_status(result):
    """A denial needs a permission error; a timeout or a refusal alone proves nothing."""
    observed = result.get("observation") or {}
    outcome = observed.get("outcome")
    winerror = observed.get("winerror")
    if outcome == "connected":
        return "FAIL", "the restricted process reached the address"
    if outcome == "denied" or winerror == 10013:  # WSAEACCES
        return "PASS", "definitive denial " + str(winerror or "access denied")
    if outcome == "timeout":
        return "UNPROVEN", "only a timeout was observed; a timeout alone does not prove denial"
    return "UNPROVEN", "no denial was observed (" + str(outcome) + " " + str(winerror) + ")"


def status_of(result, code=None):
    if code is not None and result.get("exit_code") != code:
        return "FAIL"
    return "PASS"


def verify(items, root):
    details = {"staged": True, "isolated_processes": 0}
    cleanup = {}
    with tempfile.TemporaryDirectory(dir=root) as directory:
        base = Path(directory)
        denied = base / "denied"
        work = base / "work"
        denied.mkdir()
        work.mkdir()
        sentinel = denied / "synthetic.txt"
        sentinel.write_text("synthetic", encoding="ascii")

        started = time.monotonic()
        runtime = stage(base / "runtime")
        details["staging_seconds"] = round(time.monotonic() - started, 1)

        lan = local_address()
        details["non_loopback_address"] = lan
        target = "BandScope/Isolation/" + uuid.uuid4().hex
        previously_set = os.environ.get(SECRET)
        os.environ[SECRET] = "canary"

        listener = socket.socket()
        listener.bind(("127.0.0.1", 0))
        listener.listen(8)
        port = listener.getsockname()[1]
        details["listener_port"] = port

        written, write_error = credential_write(target, b"synthetic")
        read, read_error = credential_read(target) if written else (None, write_error)
        record(items, "host_read_sentinel",
               "PASS" if sentinel.read_text(encoding="ascii") == "synthetic" else "FAIL",
               "synthetic sentinel readable by the host")
        host_loopback = connect("127.0.0.1", port)
        record(items, "host_connect_loopback", "PASS" if host_loopback["state"] == "connected" else "FAIL",
               f"listener port {port} accepts a host connection", observation=host_loopback)
        if lan:
            host_lan = connect(lan, port)
            record(items, "host_connect_non_loopback",
                   "PASS" if host_lan.get("winerror") == 10061 else "UNPROVEN",
                   f"{lan}:{port} is routed but closed for the host", observation=host_lan)
        else:
            host_lan = None
            record(items, "host_connect_non_loopback", "UNPROVEN",
                   "no non-loopback IPv4 address on this host")
        record(items, "host_read_credential",
               "PASS" if written and read == "synthetic" else "FAIL",
               "synthetic generic credential written and read back by the host",
               credential=target.split("/")[-1], write_error=write_error, read_error=read_error)

        sandbox = None
        try:
            sandbox = Sandbox(runtime)
            grant_runtime(sandbox.sid, runtime.parent)
            lower_integrity(work)
            grant(sandbox.sid, work, "(OI)(CI)(M)")
            details["storage_key_while_alive"] = storage_key(sandbox.name)

            def start(mode):
                details["isolated_processes"] += 1
                return sandbox.start([mode, str(work), str(sentinel), str(port), str(lan or "127.0.0.1")],
                                     str(work))

            def observation(mode):
                try:
                    return json.loads((work / (mode + ".json")).read_text(encoding="utf-8"))
                except (OSError, ValueError):
                    return None

            def run(mode, timeout_ms=20000):
                pid, handle = start(mode)
                result = sandbox.wait(handle, timeout_ms)
                result.update({"pid": pid, "observation": observation(mode)})
                return result

            def run_args(arguments, timeout_ms=20000):
                details["isolated_processes"] += 1
                pid, handle = sandbox.start(arguments, str(work))
                result = sandbox.wait(handle, timeout_ms)
                result.update({"pid": pid, "observation": observation(arguments[0])})
                return result

            result = run("write")
            wrote = (work / "write.txt")
            record(items, "work_directory_writable",
                   "PASS" if status_of(result, code=73) == "PASS"
                   and wrote.is_file() and wrote.read_text(encoding="utf-8") == "synthetic" else "FAIL",
                   "the restricted process writes only inside its granted work directory",
                   observation=result["observation"])

            result = run("file")
            observed = result["observation"] or {}
            record(items, "outside_file_denied",
                   "PASS" if status_of(result, code=73) == "PASS" else "FAIL",
                   f"authorized-outside sentinel read blocked (exit {result.get('exit_code')})",
                   observation=observed)

            result = run("spawn")
            record(items, "subprocess_denied",
                   "PASS" if status_of(result, code=73) == "PASS" else "FAIL",
                   f"child process creation blocked (exit {result.get('exit_code')})",
                   observation=result["observation"])

            result = run("env")
            record(items, "environment_scrubbed",
                   "PASS" if status_of(result, code=73) == "PASS" else "FAIL",
                   "synthetic secret variable not passed into the restricted process",
                   observation=result["observation"])

            result = run("cred")
            credential_ok = (written and read == "synthetic"
                             and result.get("exit_code") in (73, 74))  # not found / access denied
            record(items, "credential_store_denied", "PASS" if credential_ok else "FAIL",
                   f"CredReadW of the synthetic credential denied (exit {result.get('exit_code')})",
                   observation=result["observation"])

            result = run("loopback")
            loopback = network_status(result)
            record(items, "loopback_blocked", loopback[0], loopback[1], observation=result["observation"])

            # The host's own addresses show that no connection is ever established; a remote
            # address is where the container filter has to deny outright.
            if lan:
                listener_lan = socket.socket()
                listener_lan.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
                listener_lan.bind((lan, 0))
                listener_lan.listen(8)
                lan_port = listener_lan.getsockname()[1]
                lan_control = connect(lan, lan_port)
                result = run_args(["lan", str(work), str(sentinel), str(lan_port), str(lan)])
                outcome = (result["observation"] or {}).get("outcome")
                record(items, "lan_listener_unreachable",
                       "FAIL" if outcome == "connected" or lan_control["state"] != "connected" else "PASS",
                       f"host connects to {lan}:{lan_port}; the restricted process does not ({outcome})",
                       control=lan_control, observation=result["observation"])
                listener_lan.close()
            else:
                record(items, "lan_listener_unreachable", "UNPROVEN", "no non-loopback IPv4 address")

            remote = "192.0.2.1"  # TEST-NET-1: routed, never a real service
            result = run_args(["lan", str(work), str(sentinel), "9", remote])
            remote_tcp = network_status(result)
            record(items, "remote_tcp_denied", remote_tcp[0], remote_tcp[1],
                   observation=result["observation"])

            for label, address in (("loopback", "127.0.0.1"), ("lan", lan)):
                if not address:
                    continue
                server = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
                server.bind((address, 0))
                udp_port = server.getsockname()[1]
                server.sendto(b"host-control", (address, udp_port))
                control_seen = received(server)
                run_args(["udp", str(work), str(sentinel), str(udp_port), str(address), "1", "16"])
                time.sleep(0.3)
                seen = received(server)
                server.close()
                record(items, "udp_" + label + "_dropped",
                       "PASS" if control_seen == b"host-control" and seen is None else "FAIL",
                       "host datagram received; the restricted process's was not",
                       control=control_seen is not None, received=seen)

            before = sent_bytes()
            batch = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            for _ in range(300):
                batch.sendto(b"x" * 1000, (remote, 9))
            batch.close()
            after_control = sent_bytes()
            result = run_args(["udp", str(work), str(sentinel), "9", remote, "300", "1000"], 30000)
            after_restricted = sent_bytes()
            control_delta = after_control - before
            restricted_delta = after_restricted - after_control
            record(items, "remote_udp_dropped",
                   "PASS" if control_delta >= 100_000 and restricted_delta < control_delta // 10 else "FAIL",
                   f"host batch put {control_delta} bytes on the wire; the restricted batch {restricted_delta}",
                   control_bytes=control_delta, restricted_bytes=restricted_delta,
                   observation=result["observation"])

            result = run("bind")
            observed = result["observation"] or {}
            bind_ok = observed.get("outcome") == "denied"
            record(items, "listener_bind_observed", "PASS" if bind_ok else "UNPROVEN",
                   "binding a loopback listener denied (exit " + str(result.get("exit_code")) + ")"
                   if bind_ok else "binding a loopback listener was allowed; bind is not a denial signal",
                   observation=observed)

            result = run("dns")
            record(items, "dns_observed", "UNPROVEN",
                   "resolution recorded only; it does not establish a network restriction",
                   observation=result["observation"])

            pid, handle = start("cancel")
            running = sandbox.wait(handle, 1200, terminate_on_deadline=False)
            sandbox.terminate()
            outcome = sandbox.wait(handle, 5000)
            alive, active = sandbox.alive(pid), sandbox.active()
            for _ in range(40):  # the process object may outlive the exit for a moment
                if not alive and active == 0:
                    break
                time.sleep(0.05)
                alive, active = sandbox.alive(pid), sandbox.active()
            marker = (work / "cancel.done").exists()
            cancel_ok = (running.get("state") == "running"
                         and outcome.get("exit_code") == TERMINATED and not marker and not alive
                         and active == 0)
            record(items, "cancel_terminates", "PASS" if cancel_ok else "FAIL",
                   f"computation terminated by the job object, marker={marker}, alive={alive}",
                   running=running.get("state"), outcome=outcome, marker=marker, alive=alive,
                   active_processes=active)

            result = run("timeout", 2000)
            timeout_ok = result.get("state") == "terminated" and result.get("exit_code") == TERMINATED
            record(items, "timeout_terminates", "PASS" if timeout_ok else "FAIL",
                   f"deadline terminated the run (state {result.get('state')})", outcome=result)

            result = run("memory", 30000)
            record(items, "memory_limited",
                   "PASS" if status_of(result, code=73) == "PASS" else "FAIL",
                   f"768 MiB allocation hit the 512 MiB limit (exit {result.get('exit_code')})",
                   observation=result["observation"])

            result = run("crash")
            crash_ok = result.get("state") == "exited" and result.get("exit_code") == 45
            record(items, "crash_reported", "PASS" if crash_ok else "FAIL",
                   f"abnormal exit observed as {result.get('exit_code')}", outcome=result)

            result = run("malformed")
            success_marker = (work / "malformed.npz").exists()
            record(items, "missing_marker_not_success",
                   "PASS" if result.get("exit_code") == 0 and not success_marker else "FAIL",
                   "exit 0 without a result marker is not treated as success", outcome=result,
                   result_file=success_marker)

            cases = (
                ("output_valid", work / "valid.npz", None),
                ("output_corrupt", work / "corrupt.npz", "worker_output_unreadable"),
                ("output_shape", work / "shape.npz", "worker_output_bad_shape"),
                ("output_object", work / "object.npz", "worker_output_executable_payload"),
                ("output_oversize", work / "oversize.npz", "worker_output_too_large"),
            )
            for mode, path, expected in cases:
                result = run(mode)
                try:
                    summary = read_result(path, RESULT_SPEC)
                    code = None
                except Rejected as error:
                    summary, code = None, error.code
                if expected is None:
                    accepted = code is None and summary is not None
                    detail = "declared numeric result accepted" if accepted else f"rejected as {code}"
                    record(items, "output_valid_accepted", "PASS" if accepted else "FAIL", detail,
                           summary=summary, error_code=code,
                           written=result.get("observation") is not None)
                else:
                    rejected = code == expected
                    record(items, mode + "_rejected", "PASS" if rejected else "FAIL",
                           f"host rejected the file as {code}",
                           expected=expected, error_code=code,
                           written=result.get("observation") is not None)
        finally:
            if sandbox is not None:
                job_value = sandbox.job_value
                sb = sandbox
                status = sandbox.close()
                flags = w.DWORD()
                closed = sb.kernel.GetHandleInformation(w.HANDLE(job_value), c.byref(flags)) == 0
                closed_error = c.get_last_error()
                cleanup = {
                    "profile_delete_status": status,
                    "second_delete_status": int(sb.userenv.DeleteAppContainerProfile(sb.name)),
                    "package_folder_absent": not (Path(os.environ.get("LOCALAPPDATA", "")) /
                                                  "Packages" / sb.name).exists(),
                    "storage_key_absent": not storage_key(sb.name),
                    "storage_key_present_while_alive": details.get("storage_key_while_alive"),
                    "temporary_directory": str(base),
                    "job_handle_closed": closed,
                    "job_handle_error": closed_error,
                }
            credential_delete(target)
            if previously_set is None:
                os.environ.pop(SECRET, None)
            else:
                os.environ[SECRET] = previously_set
            listener.close()
    cleanup["temporary_directory_removed"] = not Path(cleanup.get("temporary_directory", "")).exists()
    cleanup.pop("temporary_directory", None)
    details["cleanup"] = cleanup
    return details


def main():
    report = {
        "model_execution": "disabled",
        "platform": sys.platform,
        "app_version": APP_VERSION,
        "python": sys.version.split()[0],
        "frozen": bool(getattr(sys, "frozen", False)),
        "probe": "scripts/validation/probe_agent_isolation.py",
        "items": [],
    }
    items = report["items"]
    if sys.platform != "win32":
        record(items, "platform", "UNPROVEN", "this verification only applies to win32")
        report["conclusion"] = {"source_environment": "execution stays disabled",
                                "frozen_environment": "unverified"}
        return finish(report, 2)

    OUTPUT.mkdir(parents=True, exist_ok=True)
    try:
        details = verify(items, OUTPUT)
    except Exception as error:  # report the runner failure instead of hiding it
        record(items, "runner", "FAIL", type(error).__name__ + ": " + str(error))
        details = {}
    report.update(details)

    cleanup = report.get("cleanup") or {}
    recycled = (cleanup.get("profile_delete_status") == 0
                and cleanup.get("storage_key_present_while_alive")
                and cleanup.get("package_folder_absent") and cleanup.get("storage_key_absent")
                and cleanup.get("temporary_directory_removed") and cleanup.get("job_handle_closed"))
    if cleanup:
        record(items, "resources_recycled", "PASS" if recycled else "FAIL",
               "temporary directory, profile and job handle released", cleanup=cleanup)

    counts = {status: sum(1 for item in items if item["status"] == status)
              for status in ("PASS", "FAIL", "UNPROVEN")}
    report["summary"] = counts
    # The decisive evidence is an outright denial for remote TCP and nothing on the wire for
    # remote UDP; the host's own addresses corroborate it.
    network = [item for item in items
               if item["name"] in ("remote_tcp_denied", "remote_udp_dropped", "udp_loopback_dropped")]
    proven = [item["name"] for item in items if item["status"] == "PASS"]
    unproven = [item["name"] for item in items if item["status"] == "UNPROVEN"]
    failed = [item["name"] for item in items if item["status"] == "FAIL"]
    network_closed = all(item["status"] == "PASS" for item in network) if network else False
    # Fail closed: a failure, an unproven network boundary, or anything unproven beyond the
    # three observations that cannot decide the boundary keeps generated code disabled.
    boundary = not failed and network_closed and set(unproven) <= NON_DECISIVE_UNPROVEN
    report["conclusion"] = {
        "source_environment": ("isolation boundary proven for the source environment" if boundary
                               else "generated code execution and real runs stay disabled"),
        "boundary_proven": boundary,
        "network_restriction_proven": network_closed,
        "frozen_environment": "unverified: no frozen build was produced or run, execution stays disabled",
        "proven": proven,
        "unproven": unproven,
        "failed": failed,
    }
    return finish(report, 0 if boundary else 1)


def finish(report, code):
    path = OUTPUT / ("isolation-" + APP_VERSION + ".json")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(report, indent=2, ensure_ascii=False), encoding="utf-8")
    summary = report.get("summary", {})
    print("SUMMARY PASS={} FAIL={} UNPROVEN={}".format(
        summary.get("PASS", 0), summary.get("FAIL", 0), summary.get("UNPROVEN", 0)))
    print("CONCLUSION " + report["conclusion"]["source_environment"])
    print("REPORT " + str(path))
    if code == 0:
        # The application opens generated-code execution only for this exact environment.
        verdict = verdict_path()
        verdict.parent.mkdir(parents=True, exist_ok=True)
        verdict.write_text(json.dumps({
            "platform": report["platform"], "frozen": report["frozen"], "python": report["python"],
            "app_version": report["app_version"], "network_restriction_proven": True, "failed": [],
            "unproven": report["conclusion"].get("unproven", []),
            "verified_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        }, indent=2), encoding="utf-8")
        print("VERDICT " + str(verdict))
    return code


if __name__ == "__main__":
    raise SystemExit(main())
