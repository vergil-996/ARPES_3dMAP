# -*- coding: utf-8 -*-
"""离屏子进程 GUI/交互自测 + 受限进程数值自测统一调度器（骨架）。

- 子进程运行在 ``QT_QPA_PLATFORM=offscreen`` 下，独立临时用户设置/插件目录；
- Windows 上给子进程挂 Job Object（内存、进程数、超时硬限，兜底 kill-on-close）；
- 2D/3D 测试面只能经 ``ext.canvas_test_surfaces`` 扩展点取得，本模块绝不导入
  ``bandscope.builtin.*``；
- 结果绑定工程内容 SHA-256 摘要，代码一改旧通过状态立即作废。
"""
from __future__ import annotations

import ctypes
import importlib.util
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import traceback
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

from bandscope.contracts.agent import SelfTestReport
from bandscope.contracts.errors import BandScopeError, ErrorCode
from bandscope.kernel import compat as compat_module
from bandscope.kernel import manifest as manifest_module
from bandscope.kernel import projects as projects_module

REPO_ROOT = Path(__file__).resolve().parents[2]

DEFAULT_TIMEOUT_SECONDS = 45.0
#: 离屏自测子进程的 Job Object 内存限额。实测全量随附引导（15 个随附插件 + Qt）下
#: 512 MiB 必崩（0xC00000FD / 0xC0000409）、768 MiB 出现 MemoryError、1024 MiB 随附插件
#: 部分缺失，2048 MiB 下四个官方插件自测全部通过（Wave 4 R9/R10 实测）。
DEFAULT_MEMORY_MB = 2048
DEFAULT_MAX_PROCESSES = 4
MAX_DETAIL_TEXT = 6000

NUMERIC_DEFAULT_ENTRY = "tests/selftest.py"
NUMERIC_DEFAULT_FUNCTION = "run"
NUMERIC_DEFAULT_TIMEOUT = 20.0
NUMERIC_MAX_TESTS = 16

# Windows Job Object 常量
JOB_OBJECT_LIMIT_ACTIVE_PROCESS = 0x00000008
JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE = 0x00002000
JOB_OBJECT_LIMIT_PROCESS_MEMORY = 0x00000100
JOB_OBJECT_LIMIT_JOB_MEMORY = 0x00000200
JOB_OBJECT_EXTENDED_LIMIT_INFORMATION_CLASS = 9


class SelftestError(BandScopeError):
    """自测执行器错误。"""

    def __init__(self, code: ErrorCode, message: str = "", *, details: Optional[Mapping[str, Any]] = None) -> None:
        super().__init__(code, message, details=details)


@dataclass(frozen=True)
class SelftestRequest:
    project_dir: Path
    plugin_id: Optional[str] = None
    companion_dirs: Tuple[Path, ...] = ()
    timeout: float = DEFAULT_TIMEOUT_SECONDS
    memory_mb: int = DEFAULT_MEMORY_MB
    max_processes: int = DEFAULT_MAX_PROCESSES
    load_bundled: bool = True
    bundled_root: Optional[Path] = None
    product_manifest_path: Optional[Path] = None


# --------------------------------------------------------------------------- Windows Job Object

if os.name == "nt":
    class _IO_COUNTERS(ctypes.Structure):
        _fields_ = [
            ("ReadOperationCount", ctypes.c_ulonglong),
            ("WriteOperationCount", ctypes.c_ulonglong),
            ("OtherOperationCount", ctypes.c_ulonglong),
            ("ReadTransferCount", ctypes.c_ulonglong),
            ("WriteTransferCount", ctypes.c_ulonglong),
            ("OtherTransferCount", ctypes.c_ulonglong),
        ]

    class _JOBOBJECT_BASIC_LIMIT_INFORMATION(ctypes.Structure):
        _fields_ = [
            ("PerProcessUserTimeLimit", ctypes.c_longlong),
            ("PerJobUserTimeLimit", ctypes.c_longlong),
            ("LimitFlags", ctypes.c_ulong),
            ("MinimumWorkingSetSize", ctypes.c_size_t),
            ("MaximumWorkingSetSize", ctypes.c_size_t),
            ("ActiveProcessLimit", ctypes.c_ulong),
            ("Affinity", ctypes.c_size_t),
            ("PriorityClass", ctypes.c_ulong),
            ("SchedulingClass", ctypes.c_ulong),
        ]

    class _JOBOBJECT_EXTENDED_LIMIT_INFORMATION(ctypes.Structure):
        _fields_ = [
            ("BasicLimitInformation", _JOBOBJECT_BASIC_LIMIT_INFORMATION),
            ("IoInfo", _IO_COUNTERS),
            ("ProcessMemoryLimit", ctypes.c_size_t),
            ("JobMemoryLimit", ctypes.c_size_t),
            ("PeakProcessMemoryUsed", ctypes.c_size_t),
            ("PeakJobMemoryUsed", ctypes.c_size_t),
        ]


def create_windows_job_object(memory_mb: int, max_processes: int) -> Tuple[Optional[int], str]:
    """创建带内存/进程数/关闭即杀限额的 Job Object；失败返回 (None, 原因)。"""
    if os.name != "nt":
        return None, "非 Windows 平台，未使用 Job Object"
    try:
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    except Exception as exc:  # noqa: BLE001
        return None, f"无法加载 kernel32：{exc}"
    try:
        kernel32.CreateJobObjectW.argtypes = [ctypes.c_void_p, ctypes.c_wchar_p]
        kernel32.CreateJobObjectW.restype = ctypes.c_void_p
        kernel32.SetInformationJobObject.argtypes = [
            ctypes.c_void_p, ctypes.c_int, ctypes.c_void_p, ctypes.c_ulong,
        ]
        kernel32.SetInformationJobObject.restype = ctypes.c_int
        kernel32.CloseHandle.argtypes = [ctypes.c_void_p]
        kernel32.CloseHandle.restype = ctypes.c_int
        handle = kernel32.CreateJobObjectW(None, None)
        if not handle:
            return None, f"CreateJobObjectW 失败：{ctypes.get_last_error()}"
        info = _JOBOBJECT_EXTENDED_LIMIT_INFORMATION()
        info.BasicLimitInformation.LimitFlags = (
            JOB_OBJECT_LIMIT_ACTIVE_PROCESS
            | JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
            | JOB_OBJECT_LIMIT_PROCESS_MEMORY
            | JOB_OBJECT_LIMIT_JOB_MEMORY
        )
        info.BasicLimitInformation.ActiveProcessLimit = max(1, int(max_processes))
        memory_bytes = max(64, int(memory_mb)) * 1024 * 1024
        info.ProcessMemoryLimit = memory_bytes
        info.JobMemoryLimit = memory_bytes
        ok = kernel32.SetInformationJobObject(
            handle,
            JOB_OBJECT_EXTENDED_LIMIT_INFORMATION_CLASS,
            ctypes.byref(info),
            ctypes.sizeof(info),
        )
        if not ok:
            error = ctypes.get_last_error()
            kernel32.CloseHandle(handle)
            return None, f"SetInformationJobObject 失败：{error}"
        return int(handle), ""
    except Exception as exc:  # noqa: BLE001
        return None, f"创建 Job Object 失败：{exc}"


def assign_process_to_job(handle: Optional[int], process: "subprocess.Popen[Any]") -> Tuple[bool, str]:
    if os.name != "nt" or not handle:
        return False, "未创建 Job Object"
    try:
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.AssignProcessToJobObject.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
        kernel32.AssignProcessToJobObject.restype = ctypes.c_int
        process_handle = getattr(process, "_handle", None)
        if process_handle is None:
            return False, "无法取得子进程句柄"
        ok = kernel32.AssignProcessToJobObject(handle, int(process_handle))
        if not ok:
            return False, f"AssignProcessToJobObject 失败：{ctypes.get_last_error()}"
        return True, ""
    except Exception as exc:  # noqa: BLE001
        return False, f"绑定 Job Object 失败：{exc}"


def close_windows_job_object(handle: Optional[int]) -> None:
    if os.name != "nt" or not handle:
        return
    try:
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.CloseHandle.argtypes = [ctypes.c_void_p]
        kernel32.CloseHandle.restype = ctypes.c_int
        kernel32.CloseHandle(handle)
    except Exception:  # noqa: BLE001
        pass


# --------------------------------------------------------------------------- 子进程执行


def _truncate(text: Any, limit: int = MAX_DETAIL_TEXT) -> str:
    value = str(text or "")
    if len(value) <= limit:
        return value
    return value[:limit] + "\n...（已截断）"


def _prepare_isolated_env(temp_root: Path) -> Dict[str, str]:
    home = temp_root / "home"
    appdata = temp_root / "appdata"
    localappdata = temp_root / "localappdata"
    tmp = temp_root / "tmp"
    for path in (home, appdata, localappdata, tmp):
        path.mkdir(parents=True, exist_ok=True)
    env = dict(os.environ)
    env["QT_QPA_PLATFORM"] = "offscreen"
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    env["PYTHONIOENCODING"] = "utf-8"
    env["HOME"] = str(home)
    env["USERPROFILE"] = str(home)
    env["APPDATA"] = str(appdata)
    env["LOCALAPPDATA"] = str(localappdata)
    env["TEMP"] = str(tmp)
    env["TMP"] = str(tmp)
    env["TMPDIR"] = str(tmp)
    env["BANDSCOPE_AGENT_HOME"] = str(localappdata / "BandScope" / "agent")
    env["BANDSCOPE_EXTENSION_ROOT"] = str(localappdata / "BandScope" / "extensions")
    env["BANDSCOPE_PROJECT_ROOT"] = str(localappdata / "BandScope" / "projects")
    env.pop("BANDSCOPE_BLENDER_INDEX_PATH", None)
    env["BANDSCOPE_SELFTEST"] = "1"
    existing_pythonpath = env.get("PYTHONPATH", "")
    env["PYTHONPATH"] = str(REPO_ROOT) + (os.pathsep + existing_pythonpath if existing_pythonpath else "")
    return env


def _selftest_child_command(config_path: Path) -> List[str]:
    if getattr(sys, "frozen", False):
        return [sys.executable, "--selftest-child", str(config_path)]
    return [sys.executable, "-m", "bandscope.kernel._selftest_child", str(config_path)]


def _run_child(
    config: Mapping[str, Any],
    *,
    temp_root: Path,
    timeout: float,
    memory_mb: int,
    max_processes: int,
) -> Dict[str, Any]:
    config_path = temp_root / "config.json"
    result_path = temp_root / "result.json"
    payload = dict(config)
    payload["result_path"] = str(result_path)
    config_path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    env = _prepare_isolated_env(temp_root)
    job_handle, job_error = create_windows_job_object(memory_mb, max_processes)
    job_assigned = False
    job_detail = job_error
    start = time.monotonic()
    process = None
    stdout = ""
    stderr = ""
    timed_out = False
    try:
        process = subprocess.Popen(
            _selftest_child_command(config_path),
            cwd=str(REPO_ROOT),
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
        if job_handle:
            job_assigned, assign_error = assign_process_to_job(job_handle, process)
            if not job_assigned:
                job_detail = assign_error
        try:
            stdout, stderr = process.communicate(timeout=max(0.1, float(timeout)))
        except subprocess.TimeoutExpired:
            timed_out = True
            try:
                process.kill()
            except OSError:
                pass
            try:
                stdout, stderr = process.communicate(timeout=10)
            except Exception:  # noqa: BLE001
                stdout, stderr = "", ""
    except Exception as exc:  # noqa: BLE001
        return {
            "ok": False,
            "error": f"子进程启动失败：{exc}",
            "traceback": traceback.format_exc(limit=4),
            "timed_out": False,
            "returncode": None,
            "stdout": _truncate(stdout),
            "stderr": _truncate(stderr),
            "duration": time.monotonic() - start,
            "job_object_created": bool(job_handle),
            "job_object_assigned": job_assigned,
            "job_detail": job_detail,
        }
    finally:
        close_windows_job_object(job_handle)
    duration = time.monotonic() - start
    result: Dict[str, Any] = {}
    if result_path.is_file():
        try:
            result = json.loads(result_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            result = {}
    if timed_out:
        return {
            "ok": False,
            "error": f"自测子进程超时（{timeout:.1f} 秒），已强制终止。",
            "traceback": "",
            "timed_out": True,
            "returncode": process.returncode if process is not None else None,
            "stdout": _truncate(stdout),
            "stderr": _truncate(stderr),
            "duration": duration,
            "job_object_created": bool(job_handle),
            "job_object_assigned": job_assigned,
            "job_detail": job_detail,
        }
    result.setdefault("ok", bool(result.get("passed")) and process.returncode == 0)
    result.setdefault("error", "" if result.get("ok") else f"子进程以退出码 {process.returncode if process is not None else None} 结束。")
    result.setdefault("traceback", "")
    result.setdefault("timed_out", False)
    result.setdefault("returncode", process.returncode if process is not None else None)
    result["stdout"] = _truncate(stdout)
    result["stderr"] = _truncate(stderr)
    result["duration"] = duration
    result["job_object_created"] = bool(job_handle)
    result["job_object_assigned"] = job_assigned
    result["job_detail"] = job_detail
    return result


# --------------------------------------------------------------------------- 自测声明校验


def parse_numeric_selftest(payload: Any) -> Tuple[Dict[str, Any], List[str]]:
    """校验 tests/selftest.json（schema 1）。返回 (规范化声明, 问题列表)。"""
    problems: List[str] = []
    if not isinstance(payload, Mapping):
        return {}, ["tests/selftest.json 顶层必须是对象。"]
    if payload.get("schema") != 1:
        problems.append("tests/selftest.json 只支持 schema=1。")
    entry = payload.get("entry", NUMERIC_DEFAULT_ENTRY)
    if not isinstance(entry, str) or not entry.strip():
        problems.append("selftest entry 必须是非空相对路径。")
        entry = NUMERIC_DEFAULT_ENTRY
    else:
        try:
            entry = projects_module.validate_relative_path(entry)
        except projects_module.ProjectError:
            problems.append(f"selftest entry 路径非法：{entry!r}")
            entry = NUMERIC_DEFAULT_ENTRY
        if not entry.endswith(".py"):
            problems.append("selftest entry 必须是 .py 文件。")
    function = payload.get("function", NUMERIC_DEFAULT_FUNCTION)
    if not isinstance(function, str) or not function.isidentifier():
        problems.append("selftest function 必须是合法标识符。")
        function = NUMERIC_DEFAULT_FUNCTION
    timeout = payload.get("timeout", NUMERIC_DEFAULT_TIMEOUT)
    if isinstance(timeout, bool) or not isinstance(timeout, (int, float)) or not (1 <= float(timeout) <= 30):
        problems.append("selftest timeout 必须在 1–30 秒之间。")
        timeout = NUMERIC_DEFAULT_TIMEOUT
    tests = payload.get("tests")
    normalized_tests: List[Dict[str, Any]] = []
    if not isinstance(tests, list) or not (1 <= len(tests) <= NUMERIC_MAX_TESTS):
        problems.append(f"selftest tests 必须包含 1–{NUMERIC_MAX_TESTS} 个用例。")
    else:
        seen = set()
        for index, case in enumerate(tests):
            where = f"tests[{index}]"
            if not isinstance(case, Mapping):
                problems.append(f"{where} 必须是对象。")
                continue
            name = case.get("name")
            if not isinstance(name, str) or not name.strip():
                problems.append(f"{where}.name 必须是非空字符串。")
                continue
            if name in seen:
                problems.append(f"用例名重复：{name}")
                continue
            seen.add(name)
            inputs = case.get("inputs", {})
            params = case.get("params", {})
            expected = case.get("expected")
            if not isinstance(inputs, Mapping):
                problems.append(f"{where}.inputs 必须是对象。")
                continue
            if not isinstance(params, Mapping):
                problems.append(f"{where}.params 必须是对象。")
                continue
            if not isinstance(expected, Mapping) or not expected:
                problems.append(f"{where}.expected 必须是非空对象。")
                continue
            rtol = case.get("rtol", 1e-6)
            atol = case.get("atol", 1e-9)
            if isinstance(rtol, bool) or not isinstance(rtol, (int, float)) or float(rtol) < 0:
                problems.append(f"{where}.rtol 必须是非负数字。")
                continue
            if isinstance(atol, bool) or not isinstance(atol, (int, float)) or float(atol) < 0:
                problems.append(f"{where}.atol 必须是非负数字。")
                continue
            normalized_tests.append(
                {
                    "name": name,
                    "inputs": dict(inputs),
                    "params": dict(params),
                    "expected": dict(expected),
                    "rtol": float(rtol),
                    "atol": float(atol),
                }
            )
    return (
        {
            "schema": 1,
            "entry": entry,
            "function": function,
            "timeout": float(timeout),
            "tests": normalized_tests,
        },
        problems,
    )


# --------------------------------------------------------------------------- 离屏交互自测驱动


class SelftestDriver:
    """``TestHarnessDriver`` 的离屏子进程实现骨架。

    2D/3D 测试面只经 ``ext.canvas_test_surfaces`` 扩展点取用，绝不导入
    ``bandscope.builtin.*``；Qt 仅在方法调用时按需导入并创建 offscreen 应用。
    """

    def __init__(self, runtime: Any, *, plugin_id: str, plugin_manifest: Any = None, plugin_dir: Optional[Path] = None) -> None:
        self.runtime = runtime
        self.plugin_id = str(plugin_id)
        self.plugin_manifest = plugin_manifest
        self.plugin_dir = Path(plugin_dir) if plugin_dir is not None else None
        self._surfaces: Dict[Tuple[str, str], Any] = {}
        self._snapshots: Dict[str, Any] = {}
        self._app: Any = None
        self._calls: List[str] = []

    # ------------------------------------------------------------------ 内部
    def _ensure_app(self) -> Any:
        if self._app is not None:
            return self._app
        try:
            from PyQt5 import QtWidgets
        except Exception:  # noqa: BLE001
            return None
        self._app = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])
        return self._app

    def _surface_provider(self, kind: str) -> Any:
        from bandscope.contracts.services import EXT_CANVAS_TEST_SURFACES

        for item in self.runtime.extensions.contributions(EXT_CANVAS_TEST_SURFACES):
            if getattr(item, "surface_kind", None) == kind and callable(getattr(item, "create", None)):
                return item
        return None

    def _surface(self, kind: str, view_id: str) -> Any:
        key = (kind, view_id)
        surface = self._surfaces.get(key)
        if surface is not None:
            return surface
        provider = self._surface_provider(kind)
        if provider is None:
            raise SelftestError(
                ErrorCode.SURFACE_UNAVAILABLE,
                f"扩展点 ext.canvas_test_surfaces 未提供 {kind} 测试面。",
            )
        surface = provider.create(view_id=view_id)
        self._surfaces[key] = surface
        return surface

    def _active_page_id(self) -> str:
        from bandscope.contracts.services import CORE_WORKSPACE

        workspace = self.runtime.services.lookup(CORE_WORKSPACE)
        if workspace is None:
            return ""
        try:
            page = workspace.active_page()
            return str(getattr(page, "page_id", "") or "")
        except Exception:  # noqa: BLE001
            return ""

    @staticmethod
    def _action_value(action: Any) -> str:
        value = getattr(action, "value", action)
        return str(value)

    @staticmethod
    def _record_to_dict(record: Any) -> Dict[str, Any]:
        if record is None:
            return {}
        if isinstance(record, Mapping):
            return dict(record)
        result: Dict[str, Any] = {}
        for name in getattr(record, "__dataclass_fields__", {}):
            result[name] = SelftestDriver._simple(getattr(record, name))
        return result

    @staticmethod
    def _simple(value: Any) -> Any:
        if hasattr(value, "value") and not isinstance(value, (str, int, float, bool)):
            return value.value
        if isinstance(value, (list, tuple)):
            return [SelftestDriver._simple(item) for item in value]
        return value

    # ------------------------------------------------------------------ TestHarnessDriver 协议
    def load_synthetic_data(self, kind: str) -> str:
        import numpy as np

        from bandscope.contracts.data import AxisSpec, DataKind, DataScope, DataSnapshot, ScanAxisSpec

        text = str(kind or "").strip()
        if text not in ("2d", "3d", "4d_scan"):
            raise ValueError(f"未知的合成数据类型：{kind!r}（支持 2d / 3d / 4d_scan）")
        x = AxisSpec("x", "kx", "", np.linspace(-1.0, 1.0, 10, dtype=np.float64), True, True)
        y = AxisSpec("y", "E", "", np.linspace(-0.5, 0.5, 8, dtype=np.float64), True, True)
        e = AxisSpec("e", "E", "", np.linspace(-0.25, 0.25, 6, dtype=np.float64), True, True)
        if text == "2d":
            array = np.arange(8 * 10, dtype=np.float32).reshape(8, 10) / 100.0
            snapshot = DataSnapshot(
                scope=DataScope.DISPLAYED_CURRENT,
                kind=DataKind.MAP_2D,
                source_id="synthetic:2d",
                array=array,
                axes=(x, y),
                data_generation=1,
            )
        elif text == "3d":
            array = np.arange(5 * 4 * 6, dtype=np.float32).reshape(5, 4, 6) / 100.0
            snapshot = DataSnapshot(
                scope=DataScope.DISPLAYED_CURRENT,
                kind=DataKind.VOLUME_3D,
                source_id="synthetic:3d",
                array=array,
                axes=(x, y, e),
                data_generation=2,
            )
        else:
            array = np.arange(5 * 4 * 6 * 3, dtype=np.float32).reshape(5, 4, 6, 3) / 100.0
            scan = ScanAxisSpec("time", "delay", "fs", np.linspace(0.0, 1.0, 3, dtype=np.float64), True, 3)
            snapshot = DataSnapshot(
                scope=DataScope.DISPLAYED_CURRENT,
                kind=DataKind.VOLUME_4D,
                source_id="synthetic:4d_scan",
                array=array,
                axes=(x, y, e),
                data_generation=3,
                scan=scan,
                frame_index=0,
            )
        self._snapshots[text] = snapshot
        for (surface_kind, _view_id), surface in list(self._surfaces.items()):
            self._configure_surface(surface_kind, surface, snapshot)
        self._calls.append(f"load_synthetic_data:{text}")
        return str(snapshot.source_id)

    def _configure_surface(self, surface_kind: str, surface: Any, snapshot: Any) -> None:
        try:
            if surface_kind == "2d" and callable(getattr(surface, "set_map", None)):
                surface.set_map(snapshot)
            elif surface_kind == "3d" and callable(getattr(surface, "set_volume", None)):
                surface.set_volume(snapshot)
        except Exception:  # noqa: BLE001 - 测试面配置失败不影响上层明确断言
            pass

    def find_slot_widgets(self, slot_id: str, anchor_id: Optional[str] = None) -> Sequence[Any]:
        app = self._ensure_app()
        if app is None:
            return []
        matches: List[Any] = []
        for widget in app.allWidgets():
            slot_prop = widget.property("bandscope_slot_id") or widget.property("slot_id")
            name = widget.objectName() or ""
            if slot_prop != slot_id and name != slot_id:
                continue
            if anchor_id is not None:
                anchor_prop = widget.property("bandscope_anchor_id") or widget.property("anchor_id")
                relative_prop = widget.property("bandscope_anchor_relative_to")
                if anchor_prop != anchor_id and relative_prop != anchor_id:
                    continue
            matches.append(widget)
        self._calls.append(f"find_slot_widgets:{slot_id}")
        return matches

    def _find_control(self, target: str, methods: Tuple[str, ...], *, match_text: bool = False) -> Any:
        """Prefer a unique visible control. Offscreen tests may construct a single unshown copy."""
        if not target.strip():
            return None
        app = self._ensure_app()
        if app is None:
            return None
        matches = []
        for widget in app.allWidgets():
            if not any(callable(getattr(widget, name, None)) for name in methods):
                continue
            exact = widget.objectName() == target
            if not exact:
                if not match_text:
                    continue
                texts = (getattr(widget, "text", lambda: "")(), widget.windowTitle(),
                         widget.toolTip(), widget.accessibleName())
                if target not in texts:
                    continue
            matches.append((widget, exact))
        # A disabled visible button must not cause a click on a hidden copy.
        visible = [item for item in matches if item[0].isVisible()]
        choices = visible or matches
        named = [item for item in choices if item[1]]
        enabled = [widget for widget, _ in named or choices if widget.isEnabled()]
        return enabled[0] if len(enabled) == 1 else None

    def click_widget(self, object_name_or_text: str) -> bool:
        target = str(object_name_or_text)
        widget = self._find_control(target, ("click", "trigger"), match_text=True)
        if widget is None:
            return False
        click = getattr(widget, "click", None)
        if callable(click):
            click()
        else:
            widget.trigger()
        self._calls.append(f"click_widget:{target}")
        return True

    def set_control_value(self, object_name: str, value: Any) -> bool:
        target = str(object_name)
        methods = ("setValue", "setCurrentText", "setText", "setChecked")
        widget = self._find_control(target, methods)
        if widget is None:
            return False
        for name, convert in zip(methods, (lambda x: x, str, str, bool)):
            setter = getattr(widget, name, None)
            if callable(setter):
                setter(convert(value))
                self._calls.append(f"set_control_value:{target}")
                return True
        return False

    def dispatch_2d_pointer(
        self,
        view_id: str,
        phase: str,
        *,
        data_xy: Optional[Tuple[float, float]] = None,
        button: str = "left",
        modifiers: Sequence[str] = (),
    ) -> str:
        from bandscope.contracts.canvas import PointerEvent2D

        surface = self._surface("2d", view_id)
        snapshot = self._snapshots.get("2d")
        if snapshot is not None and callable(getattr(surface, "set_map", None)):
            try:
                surface.set_map(snapshot)
            except Exception:  # noqa: BLE001
                pass
        viewport = (0.0, 0.0)
        if data_xy is not None and callable(getattr(surface, "map_data_to_viewport", None)):
            mapped = surface.map_data_to_viewport(float(data_xy[0]), float(data_xy[1]))
            if mapped is not None:
                viewport = (float(mapped[0]), float(mapped[1]))
        event = PointerEvent2D(
            view_id=str(view_id),
            page_id=self._active_page_id(),
            phase=phase,  # type: ignore[arg-type]
            button=button,  # type: ignore[arg-type]
            modifiers=frozenset(str(item) for item in modifiers),
            viewport_xy=viewport,
            data_xy=(float(data_xy[0]), float(data_xy[1])) if data_xy is not None else None,
            in_axes=True,
            pixel_tolerance_data=(0.0, 0.0),
        )
        action = surface.dispatch_pointer(event)
        self._calls.append(f"dispatch_2d_pointer:{phase}")
        return self._action_value(action)

    def dispatch_3d_pointer(
        self,
        view_id: str,
        phase: str,
        *,
        viewport_xy: Optional[Tuple[float, float]] = None,
        ray: Optional[Any] = None,
        button: str = "left",
        modifiers: Sequence[str] = (),
    ) -> str:
        from bandscope.contracts.canvas import PointerEvent3D, RaySegment3D

        surface = self._surface("3d", view_id)
        snapshot = self._snapshots.get("3d") or self._snapshots.get("4d_scan")
        if snapshot is not None and callable(getattr(surface, "set_volume", None)):
            try:
                surface.set_volume(snapshot)
            except Exception:  # noqa: BLE001
                pass
        viewport = (float(viewport_xy[0]), float(viewport_xy[1])) if viewport_xy is not None else (0.5, 0.5)
        if ray is None:
            pick = getattr(surface, "pick_ray", None)
            if callable(pick):
                ray = pick(viewport)
            else:
                ray = RaySegment3D(origin_world=(0.0, 0.0, 0.0), direction_world=(0.0, 0.0, 1.0))
        event = PointerEvent3D(
            view_id=str(view_id),
            page_id=self._active_page_id(),
            phase=phase,  # type: ignore[arg-type]
            button=button,  # type: ignore[arg-type]
            modifiers=frozenset(str(item) for item in modifiers),
            viewport_xy=viewport,
            ray=ray,
            display_scope="static_3d",
        )
        action = surface.dispatch_pointer(event)
        self._calls.append(f"dispatch_3d_pointer:{phase}")
        return self._action_value(action)

    def workspace(self) -> Mapping[str, Any]:
        from bandscope.contracts.services import CORE_WORKSPACE

        workspace = self.runtime.services.lookup(CORE_WORKSPACE)
        if workspace is None:
            return {
                "available": False,
                "views": [],
                "pages": [],
                "sources": [],
                "active_view": None,
                "active_page": None,
                "plugin_active": self.runtime.active_instance(self.plugin_id) is not None,
            }
        views = [self._record_to_dict(item) for item in workspace.list_views()]
        pages = [self._record_to_dict(item) for item in workspace.list_pages()]
        sources = [self._record_to_dict(item) for item in workspace.list_sources()]
        return {
            "available": True,
            "views": views,
            "pages": pages,
            "sources": sources,
            "active_view": self._record_to_dict(workspace.active_view()),
            "active_page": self._record_to_dict(workspace.active_page()),
            "view_count": len(views),
            "empty_view_count": sum(1 for item in views if item.get("view_state") in ("empty", "ViewState.EMPTY")),
            "plugin_active": self.runtime.active_instance(self.plugin_id) is not None,
        }

    def overlays(self, view_id: str) -> Sequence[Mapping[str, Any]]:
        summaries: List[Mapping[str, Any]] = []
        for (surface_kind, cached_view_id), surface in list(self._surfaces.items()):
            if cached_view_id != view_id:
                continue
            getter = getattr(surface, "overlays", None)
            if not callable(getter):
                continue
            for item in getter():
                if isinstance(item, Mapping):
                    summaries.append(dict(item))
                    continue
                summary: Dict[str, Any] = {
                    "type": type(item).__name__,
                    "id": getattr(item, "id", "") or getattr(item, "hit_id", ""),
                    "surface_kind": surface_kind,
                }
                if hasattr(item, "data_xy"):
                    summary["data_xy"] = tuple(getattr(item, "data_xy"))
                if hasattr(item, "data_xyz"):
                    summary["data_xyz"] = tuple(getattr(item, "data_xyz"))
                summaries.append(summary)
        return summaries

    def trigger_hot_reload(self) -> Mapping[str, Any]:
        receipt = self.runtime.reload_plugin(self.plugin_id)
        return receipt.to_dict()

    def unload_plugin(self) -> Mapping[str, Any]:
        runtime = self.runtime
        runtime.deactivate_plugin(self.plugin_id)
        residual_services = [
            entry.service_id
            for entry in runtime.services.entries()
            if entry.owner_plugin_id == self.plugin_id
        ]
        residual_contributions = [
            record.extension_point
            for record in runtime.extensions.all_records()
            if record.owner_plugin_id == self.plugin_id
        ]
        subscribers = runtime.events.subscription_count_for_owner(self.plugin_id)
        active = runtime.active_instance(self.plugin_id) is not None
        return {
            "ok": not active and not residual_services and not residual_contributions,
            "active": active,
            "residual_services": residual_services,
            "residual_contributions": residual_contributions,
            "residual_subscribers": subscribers,
        }

    def snapshot(self) -> Mapping[str, Any]:
        return {
            "plugin_id": self.plugin_id,
            "calls": list(self._calls),
            "synthetic_sources": sorted(self._snapshots),
            "surfaces": [list(key) for key in sorted(self._surfaces)],
        }

    def close(self) -> None:
        for surface in list(self._surfaces.values()):
            closer = getattr(surface, "close", None)
            if callable(closer):
                try:
                    closer()
                except Exception:  # noqa: BLE001
                    pass
        self._surfaces.clear()


# --------------------------------------------------------------------------- 公共入口


def run_selftest(
    project_dir: str | Path,
    *,
    plugin_id: Optional[str] = None,
    companion_dirs: Sequence[str | Path] = (),
    timeout: float = DEFAULT_TIMEOUT_SECONDS,
    memory_mb: int = DEFAULT_MEMORY_MB,
    max_processes: int = DEFAULT_MAX_PROCESSES,
    load_bundled: bool = True,
    bundled_root: Optional[str | Path] = None,
    product_manifest_path: Optional[str | Path] = None,
    run_default_smoke: bool = True,
) -> SelfTestReport:
    """运行一个插件工程（及可选显式伴随工程）的静态检查 + 数值自测 + 离屏交互自测。"""
    started = time.monotonic()
    source_dir = Path(project_dir)
    companion_paths = [Path(p) for p in (companion_dirs or ())]
    details: Dict[str, Any] = {
        "numeric_state": "not_run",
        "interaction_state": "not_run",
        "smoke_state": "not_run",
        "static_problems": [],
        "project_dir": str(source_dir),
        "companion_digests": {},
        "dependency_versions": {},
    }
    pid = str(plugin_id or source_dir.name)
    digest = ""
    try:
        digest = projects_module.compute_tree_digest(source_dir)
    except projects_module.ProjectError as exc:
        details["static_problems"] = [exc.message]
        return SelfTestReport(
            project_id=pid,
            content_sha256="",
            numeric_passed=False,
            interaction_passed=False,
            static_check_passed=False,
            details=details,
            duration_seconds=time.monotonic() - started,
        )
    check = projects_module.check_project_directory(source_dir, app_version=compat_module.KERNEL_APP_VERSION)
    details["static_problems"] = list(check.problems)
    if not check.ok or check.manifest is None:
        details["static_error"] = "；".join(check.problems[:3])
        return SelfTestReport(
            project_id=pid,
            content_sha256=digest,
            numeric_passed=False,
            interaction_passed=False,
            static_check_passed=False,
            details=details,
            duration_seconds=time.monotonic() - started,
        )
    manifest = check.manifest
    pid = str(plugin_id or manifest.id)
    details["dependency_versions"][pid] = str(manifest.version)
    companion_info_list: List[Tuple[str, Path, str]] = []
    for cpath in companion_paths:
        try:
            cdigest = projects_module.compute_tree_digest(cpath)
        except projects_module.ProjectError as exc:
            details["static_problems"].append(f"伴随工程 {cpath}: {exc.message}")
            return SelfTestReport(
                project_id=pid,
                content_sha256=digest,
                numeric_passed=False,
                interaction_passed=False,
                static_check_passed=False,
                details=details,
                duration_seconds=time.monotonic() - started,
            )
        ccheck = projects_module.check_project_directory(cpath, app_version=compat_module.KERNEL_APP_VERSION)
        if not ccheck.ok or ccheck.manifest is None:
            details["static_problems"].extend(ccheck.problems)
            details["static_error"] = "；".join(ccheck.problems[:3])
            return SelfTestReport(
                project_id=pid,
                content_sha256=digest,
                numeric_passed=False,
                interaction_passed=False,
                static_check_passed=False,
                details=details,
                duration_seconds=time.monotonic() - started,
            )
        cid = ccheck.manifest.id
        details["companion_digests"][cid] = cdigest
        details["dependency_versions"][cid] = str(ccheck.manifest.version)
        companion_info_list.append((cid, cpath, cdigest))
    builtin_root_value = str(Path(bundled_root).resolve()) if bundled_root is not None else None
    product_manifest_value = (
        str(Path(product_manifest_path).resolve()) if product_manifest_path is not None else None
    )

    numeric_passed = False
    interaction_passed = False

    # ---------------- 数值自测 ----------------
    if manifest.selftest.numeric:
        selftest_file = source_dir / manifest.selftest.numeric
        details["numeric_state"] = "failed"
        try:
            raw_payload = json.loads(selftest_file.read_text(encoding="utf-8-sig"))
        except (OSError, ValueError) as exc:
            details["numeric_error"] = f"无法读取 {manifest.selftest.numeric}：{exc}"
        else:
            spec, problems = parse_numeric_selftest(raw_payload)
            if problems:
                details["numeric_error"] = "；".join(problems[:5])
            else:
                entry_rel = str(spec["entry"])
                entry_path = source_dir / entry_rel
                if not entry_path.is_file():
                    details["numeric_error"] = f"找不到数值自测入口：{entry_rel}"
                else:
                    with tempfile.TemporaryDirectory(prefix="bandscope-selftest-num-") as tmp:
                        temp_root = Path(tmp)
                        copy_root = temp_root / "project"
                        try:
                            files = projects_module._read_tree(source_dir, enforce_limits=True, reject_symlinks=True)
                            projects_module._write_tree(copy_root, files)
                        except projects_module.ProjectError as exc:
                            details["numeric_error"] = exc.message
                        else:
                            result = _run_child(
                                {
                                    "mode": "numeric",
                                    "project_dir": str(copy_root),
                                    "spec": spec,
                                },
                                temp_root=temp_root,
                                timeout=min(float(timeout), float(spec["timeout"])),
                                memory_mb=memory_mb,
                                max_processes=max_processes,
                            )
                            details["numeric_result"] = {
                                key: result.get(key)
                                for key in ("ok", "passed", "cases", "error", "timed_out", "returncode", "duration", "stdout", "stderr")
                                if key in result
                            }
                            details["job_object_created"] = bool(result.get("job_object_created"))
                            details["job_object_assigned"] = bool(result.get("job_object_assigned"))
                            if result.get("ok") and result.get("passed"):
                                numeric_passed = True
                                details["numeric_state"] = "passed"
                            else:
                                details["numeric_error"] = result.get("error") or "数值自测未通过。"
    # ---------------- 交互自测 ----------------
    if manifest.selftest.interaction:
        interaction_file = source_dir / manifest.selftest.interaction
        details["interaction_state"] = "failed"
        if not interaction_file.is_file():
            details["interaction_error"] = f"找不到交互自测脚本：{manifest.selftest.interaction}"
        else:
            with tempfile.TemporaryDirectory(prefix="bandscope-selftest-ui-") as tmp:
                temp_root = Path(tmp)
                copy_root = temp_root / "project"
                try:
                    files = projects_module._read_tree(source_dir, enforce_limits=True, reject_symlinks=True)
                    projects_module._write_tree(copy_root, files)
                    copied_companions: List[str] = []
                    for idx, (_cid, cpath, _cdig) in enumerate(companion_info_list):
                        c_dest = temp_root / f"companion_{idx}"
                        c_files = projects_module._read_tree(cpath, enforce_limits=True, reject_symlinks=True)
                        projects_module._write_tree(c_dest, c_files)
                        copied_companions.append(str(c_dest))
                except projects_module.ProjectError as exc:
                    details["interaction_error"] = exc.message
                else:
                    result = _run_child(
                        {
                            "mode": "interaction",
                            "project_dir": str(copy_root),
                            "companion_dirs": copied_companions,
                            "plugin_id": pid,
                            "ui_selftest": manifest.selftest.interaction,
                            "load_bundled": bool(load_bundled),
                            "bundled_root": builtin_root_value,
                            "product_manifest_path": product_manifest_value,
                        },
                        temp_root=temp_root,
                        timeout=float(timeout),
                        memory_mb=memory_mb,
                        max_processes=max_processes,
                    )
                    details["interaction_result"] = {
                        key: result.get(key)
                        for key in ("ok", "passed", "error", "traceback", "timed_out", "returncode", "duration", "stdout", "stderr")
                        if key in result
                    }
                    details["job_object_created"] = bool(result.get("job_object_created"))
                    details["job_object_assigned"] = bool(result.get("job_object_assigned"))
                    if result.get("ok") and result.get("passed"):
                        interaction_passed = True
                        details["interaction_state"] = "passed"
                    else:
                        details["interaction_error"] = result.get("error") or "交互自测未通过。"
    elif run_default_smoke:
        # 未声明 tests/ui_selftest.py 时，自动在离屏子进程执行最小冒烟检查：
        # 引导内核 → 激活插件 → 刷新外壳槽位/菜单（若可用）→ 卸载零残留。
        details["smoke_state"] = "failed"
        with tempfile.TemporaryDirectory(prefix="bandscope-selftest-smoke-") as tmp:
            temp_root = Path(tmp)
            copy_root = temp_root / "project"
            try:
                files = projects_module._read_tree(source_dir, enforce_limits=True, reject_symlinks=True)
                projects_module._write_tree(copy_root, files)
            except projects_module.ProjectError as exc:
                details["smoke_error"] = exc.message
            else:
                result = _run_child(
                    {
                        "mode": "smoke",
                        "project_dir": str(copy_root),
                        "plugin_id": pid,
                        "load_bundled": bool(load_bundled),
                        "bundled_root": builtin_root_value,
                        "product_manifest_path": product_manifest_value,
                    },
                    temp_root=temp_root,
                    timeout=float(timeout),
                    memory_mb=memory_mb,
                    max_processes=max_processes,
                )
                details["smoke_result"] = {
                    key: result.get(key)
                    for key in ("ok", "passed", "error", "traceback", "timed_out", "returncode", "duration", "unload", "slot_refresh")
                    if key in result
                }
                details["job_object_created"] = bool(result.get("job_object_created"))
                details["job_object_assigned"] = bool(result.get("job_object_assigned"))
                if result.get("ok") and result.get("passed"):
                    details["smoke_state"] = "passed"
                else:
                    details["smoke_error"] = result.get("error") or "最小离屏冒烟测试未通过。"

    return SelfTestReport(
        project_id=pid,
        content_sha256=digest,
        numeric_passed=numeric_passed,
        interaction_passed=interaction_passed,
        static_check_passed=True,
        details=details,
        duration_seconds=time.monotonic() - started,
    )


def content_bound_passed(
    report: SelfTestReport,
    project_dir: str | Path,
    *,
    companion_dirs: Sequence[str | Path] = (),
) -> bool:
    """报告是否通过且主工程与全部伴随工程的内容摘要均未变化（任一工程改动即作废）。"""
    try:
        current = projects_module.compute_tree_digest(Path(project_dir))
    except projects_module.ProjectError:
        return False
    if not (report.passed and report.content_sha256 and report.content_sha256 == current):
        return False
    recorded = dict((report.details or {}).get("companion_digests") or {})
    if recorded or companion_dirs:
        current_companions: Dict[str, str] = {}
        for cpath in companion_dirs or ():
            p = Path(cpath)
            try:
                loaded = manifest_module.load_manifest_dir(p, origin=projects_module.PluginOrigin.LOCAL_UNSIGNED)
                if not loaded.ok or loaded.manifest is None:
                    return False
                current_companions[loaded.manifest.id] = projects_module.compute_tree_digest(p)
            except projects_module.ProjectError:
                return False
        if current_companions != recorded:
            return False
    return True
