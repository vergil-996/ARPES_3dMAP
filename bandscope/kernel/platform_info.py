"""Keep optional Windows inventory services off the single-threaded startup path."""
from __future__ import annotations

import sys


def warm_platform_info() -> None:
    """Populate Python's ordinary platform caches before loading numerical libraries.

    On Windows, importing SciPy can call platform.machine() via NumPy. CPython's
    optional WMI lookup has no deadline. Its built-in non-WMI branch uses the
    OS version and native architecture reported by Windows itself. Use that
    branch only during startup, without unloading modules or patching sys.modules.
    """
    if sys.platform != "win32":
        return
    import platform
    import threading

    query = getattr(platform, "_wmi_query", None)
    if not callable(query) or threading.active_count() != 1 or threading.current_thread() is not threading.main_thread():
        return

    def unavailable(*_args):
        raise OSError("Optional WMI lookup disabled while caching platform information")

    try:
        platform._wmi_query = unavailable
        platform.uname()
        platform.platform()
    finally:
        platform._wmi_query = query
