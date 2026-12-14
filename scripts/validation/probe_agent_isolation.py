"""Fail-closed Windows prototype. Fixed synthetic input only. No user or model program accepted."""
import ctypes as c
import json
import os
from pathlib import Path
import socket
import sys
import tempfile

from bandscope.agent import sandbox as launcher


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


def run(mode, sentinel, port, runtime=None):
    """One probe run through the production launcher: an exit code or 'terminated'."""
    box = launcher.Sandbox(runtime or sys.executable, prefix="BandScope.Probe.")
    try:
        if runtime is not None:
            launcher.grant_runtime(box.sid, runtime.parent)
        _pid, handle = box.start(PROBE, [mode, sentinel, port], os.environ["SystemRoot"])
        result = box.wait(handle, 2000 if mode == "timeout" else 15000)
        return "terminated" if result["state"] == "terminated" else result["exit_code"]
    finally:
        status = box.close()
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
            runtime = (launcher.stage_runtime(Path(directory) / "runtime")
                       if "--staged" in sys.argv else None)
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
