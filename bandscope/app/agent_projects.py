# -*- coding: utf-8 -*-
"""插件制作的宿主门面：ProjectHost（工具执行器、卡片、用户操作与已加载插件动作）。

本模块把工程仓库（extensions.projects）、打包安装服务（extensions.packaging）、窗口内试用
（extensions.trial）与已加载插件动作门面（extensions.plugin_host.PluginSession）接到 Agent
任务控制器与 Agent 窗口的插件卡片上。

约定：
- 不在模块导入时导入 Qt。文件对话框、源码/差异查看窗口与文件管理器都在对应的用户操作里
  才惰性导入 PyQt5；工具执行器（handlers）完全无界面。
- 制作工具只操作绑定的工程目录与相对路径；回执携带工程 id、版本、内容摘要（以及文件摘要），
  不回显绝对机器路径。安装、导出与选择外部目录只由 user_action（用户点击）触发。
- 合成自测的磁盘约定（也可通过 query_plugin_api 的 project_selftest 章节查询）：
    tests/selftest.json  声明测试（schema 1）
    tests/selftest.py    入口模块，函数 run(inputs, params) -> dict[str, 数值数组/标量]
  selftest.json 字段：schema=1、entry（默认 tests/selftest.py，工程内相对 .py 路径）、
  function（默认 run）、timeout（1~30 秒，默认 20）、tests（1~16 个用例）：每个用例包含
  name、inputs（名称 -> 标量或嵌套数值列表，转 float64）、params（JSON 对象）、
  expected（名称 -> 期望数值数组，非空）、可选 rtol/atol（默认 1e-6/1e-9）。
  宿主先做静态检查，再把当前工程复制到临时工作目录，在受限进程中逐用例执行；每个用例的
  返回值由子进程写入 result.npz，经 worker_output.read_result 校验（float64、形状与期望一致、
  不允许对象 dtype 或额外字段、拒绝无穷）后与 expected 用 allclose 比较。受限进程使用
  Windows AppContainer + Job Object，只使用合成数据，不读取实验数据；隔离不可用时如实返回
  state="not_run"、error_code="isolation_unavailable"，绝不降级为普通 Python 进程。
  没有 tests/selftest.json 的工程不做数值测试：test_project 返回 state="not_run" 并列出实际完成
  的静态检查，不伪造通过。
- 加载/重载只走 TrialManager，不安装、不导出、不写正式登记表。策略层在调用 handler 前已完成
  本次操作的确认；handler 传给 TrialManager 的 confirm 只在重新核对工程摘要仍等于检查结果时
  才接受，不弹第二次确认。
"""
from __future__ import annotations

import hashlib
import inspect
import json
import os
import re
import shutil
import tempfile
import time
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence, Tuple

import numpy as np

from bandscope.agent.tools import failure
from bandscope.agent.worker_output import FieldSpec, ResultSpec, read_result
from bandscope.app_metadata import APP_VERSION
from bandscope.extensions import api_reference
from bandscope.extensions.api import (
    PluginError,
    PluginManifest,
    normalize_plugin_id,
    parse_action_id,
)
from bandscope.extensions.packaging import (
    BuildError,
    content_fingerprint,
    export_project,
    install_project,
)
from bandscope.extensions.projects import (
    ProjectError,
    ProjectInfo,
    ProjectStore,
    file_sha256,
    validate_relative_path,
)

AUTHORING_TOOL_NAMES = (
    "query_plugin_api",
    "list_projects",
    "find_project",
    "read_project_file",
    "write_project_file",
    "delete_project_file",
    "diff_project",
    "check_project",
    "test_project",
    "load_project",
    "reload_project",
)
PLUGIN_ACTION_TOOL_NAMES = (
    "list_plugin_actions",
    "describe_plugin_action",
    "run_plugin_action",
)
USER_ACTIONS = (
    "open",
    "install",
    "export",
    "source",
    "diff",
    "folder",
    "open_dir",
    "reload",
    "restore",
    "restore_previous",
    "end_trial",
)
#: 控制器 / 界面使用的动作键别名（与 user_action 接受的另一组名称等价）。
_ACTION_ALIASES = {
    "open_dir": "folder",
    "restore_previous": "restore",
}

SELFTEST_DECLARATION = "tests/selftest.json"
SELFTEST_DEFAULT_ENTRY = "tests/selftest.py"
SELFTEST_MAX_BYTES = 128 * 1024
SELFTEST_MAX_CASES = 16
SELFTEST_MAX_FIELDS = 16
SELFTEST_MAX_INPUT_BYTES = 4 * 1024 * 1024
SELFTEST_DEFAULT_TIMEOUT = 20.0
SELFTEST_MAX_TIMEOUT = 30.0
MAX_REQUEST_HISTORY = 512
MAX_DIFF_CHARS = 6000
MAX_FILE_DIFF_CHARS = 2500
MAX_ERRORS = 8
MAX_SOURCE_CHARS = 200_000

#: 制作模式下随 query_plugin_api 返回给模型的离线接口提示与范例（不读磁盘）。
AUTHORING_API_GUIDE = (
    "接口 7（PluginHostV7）：在 plugin.json 声明 api_version: 7 且 capabilities 包含 "
    "host_axis_slices 后，可在 create_panel(host) 返回的面板里放按钮请求宿主操作 "
    "host.create_axis_slices(page_id=None, *, planes=(\"xy\", \"xz\", \"yz\"), show=True, trial=False)。"
    "它只接受当前活动数据源里当前显示的三维主页（否则 not_current_page / inactive_source / "
    "not_3d_page）；一次冻结来源生成三张切片；试用不建页、不写文件；回执含 ok、status、code、"
    "message、registered、slices、completed_planes、failed_planes 等字段。范例：\n"
    "from PyQt5.QtWidgets import QPushButton, QVBoxLayout, QWidget\n"
    "from bandscope.extensions.api import Plugin as BasePlugin, PluginHostV7\n\n"
    "class Plugin(BasePlugin):\n"
    "    def create_panel(self, host: PluginHostV7):\n"
    "        self.host = host\n"
    "        self.panel = QWidget()\n"
    "        layout = QVBoxLayout(self.panel)\n"
    "        button = QPushButton(\"生成 XY / XZ / YZ 切片\")\n"
    "        button.clicked.connect(lambda: self.host.create_axis_slices())\n"
    "        layout.addWidget(button)\n"
    "        return self.panel\n\n"
    "    def release(self):\n"
    "        self.panel = None\n"
    "完整说明查询 query_plugin_api 的 section=\"axis_slices_v7\"；"
    "助手能直接操作、插件可请求与当前不支持的对照见 docs/development/plugin-capability-inventory.md。"
)

_FIELD_NAME_RE = re.compile(r"[A-Za-z][A-Za-z0-9_]{0,31}")
_CASE_NAME_RE = re.compile(r"[A-Za-z0-9_-]{1,64}")
_ABS_PATH_RE = re.compile(r"(?:[A-Za-z]:[\\/]|\\\\)[^\s'\"<>|,;，。；：）)】\]]*")


# ---------------------------------------------------------------------------
# 回执清洗与通用小工具
# ---------------------------------------------------------------------------
def _scrub_paths(text, roots=()) -> str:
    value = str(text if text is not None else "")
    variants: List[str] = []
    for root in roots or ():
        if not root:
            continue
        raw = str(root)
        for item in (raw, raw.replace("\\", "/"), raw.replace("/", "\\")):
            if item and item not in variants:
                variants.append(item)
    for item in sorted(variants, key=len, reverse=True):
        value = value.replace(item, "<path>")
    return _ABS_PATH_RE.sub("<path>", value)


def _scrub(text, roots=(), limit: int = 300) -> str:
    value = _scrub_paths(text, roots)
    value = re.sub(r"\s+", " ", value).strip()
    if limit and len(value) > int(limit):
        value = value[: max(1, int(limit) - 1)] + "…"
    return value


def _clip_text(text, limit: int) -> Tuple[str, bool]:
    value = str(text or "")
    if len(value) <= int(limit):
        return value, False
    return value[: max(1, int(limit) - 16)] + "\n…（已截断）", True


def _sanitize_json(value, roots=()):
    if isinstance(value, Mapping):
        return {str(key): _sanitize_json(item, roots) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_sanitize_json(item, roots) for item in value]
    if isinstance(value, str):
        return _scrub_paths(value, roots)
    if value is None or isinstance(value, (bool, int, float)):
        return value
    native = getattr(value, "tolist", None)
    if callable(native):
        try:
            return _sanitize_json(native(), roots)
        except Exception:
            pass
    return _scrub_paths(str(value), roots)


def _bounds_error(message: str = "", **extra) -> dict:
    receipt = failure(
        "invalid_arguments",
        field="",
        expected="",
        reason=extra.pop("reason", "invalid_value"),
        next_action="按字段约束修正后只重试该步。",
        executed=False,
    )
    receipt.update(extra)
    if message:
        receipt["message"] = _scrub(message, limit=200)
    return receipt


def _json_safe(value):
    if value is None or isinstance(value, (bool, int, float, str)):
        return value
    if isinstance(value, Mapping):
        return {str(key): _json_safe(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_json_safe(item) for item in value]
    return _scrub(str(value), limit=200)


def _cancel_requested(cancelled) -> bool:
    """Accept None, callable, CancelToken (.cancelled) or threading.Event."""
    if cancelled is None:
        return False
    try:
        flag = getattr(cancelled, "cancelled", None)
        if flag is not None:
            return bool(flag() if callable(flag) else flag)
        is_set = getattr(cancelled, "is_set", None)
        if callable(is_set):
            return bool(is_set())
        if callable(cancelled):
            return bool(cancelled())
    except Exception:
        return True
    return False


def _report_progress(progress, fraction, message) -> None:
    if progress is None:
        return
    try:
        progress(float(fraction), str(message))
    except Exception:
        pass


# ---------------------------------------------------------------------------
# 受限期合成自测子进程
# ---------------------------------------------------------------------------
_TEST_CHILD = r'''
import json
import os
import runpy
import sys

import numpy as np


class Contract(BaseException):
    def __init__(self, reason, field=""):
        super().__init__(reason)
        self.reason = reason
        self.field = field


work = sys.argv[1]
with open(os.path.join(work, "request.json"), encoding="utf-8") as handle:
    request = json.load(handle)
project = os.path.join(work, "project")
sys.path.insert(0, project)
with np.load(os.path.join(work, "input.npz"), allow_pickle=False) as archive:
    inputs = {name: np.array(archive[name], dtype=np.float64) for name in archive.files}
try:
    namespace = runpy.run_path(os.path.join(project, request["entry"]))
    function = namespace.get(request["function"])
    if not callable(function):
        raise Contract("missing_entry")
    returned = function(inputs, request["params"])
    if not isinstance(returned, dict):
        raise Contract("missing_field")
    fields = {}
    for name in request["fields"]:
        if name not in returned:
            raise Contract("missing_field", name)
        fields[name] = np.asarray(returned[name], dtype=np.float64)
    meta = np.array(json.dumps({"units": {}}))
    np.savez(os.path.join(work, "result.npz"), __meta__=meta, **fields)
except Contract as error:
    with open(os.path.join(work, "contract.json"), "w", encoding="utf-8") as handle:
        json.dump({"reason": error.reason, "field": str(error.field)[:64]}, handle)
    sys.exit(32)
except BaseException as error:
    with open(os.path.join(work, "error.json"), "w", encoding="utf-8") as handle:
        json.dump({"type": type(error).__name__[:64], "message": str(error)[:300]}, handle)
    sys.exit(1)
sys.exit(0)
'''


def _remove_tree(path) -> None:
    target = Path(path)
    for _attempt in range(40):
        try:
            shutil.rmtree(str(target))
            return
        except FileNotFoundError:
            return
        except OSError:
            time.sleep(0.05)


class _ProjectTestRunner:
    """一次 test_project 调用使用的受限进程会话（AppContainer + Job Object）。"""

    def __init__(self, root=None, timeout: float = SELFTEST_DEFAULT_TIMEOUT):
        self.root = Path(root) if root is not None else None
        self.timeout = float(timeout)
        self._base = None
        self._sandbox = None
        self._sandbox_module = None
        self._seconds = float(timeout)
        self._aborted = False

    def _ensure(self):
        if self._sandbox is not None:
            return
        from bandscope.agent import sandbox

        if not sandbox.available():
            raise OSError("platform_not_supported")
        base = self.root or (Path(tempfile.gettempdir()) / "bandscope-project-tests")
        base.mkdir(parents=True, exist_ok=True)
        self._base = Path(tempfile.mkdtemp(prefix="session-", dir=base))
        runtime = sandbox.stage_runtime(self._base / "runtime")
        self._sandbox = sandbox.Sandbox(runtime)
        self._sandbox_module = sandbox
        sandbox.grant(self._sandbox.sid, self._base / "runtime", "(OI)(CI)(RX)")

    @contextmanager
    def workdir(self):
        self._ensure()
        sandbox = self._sandbox_module
        work = Path(tempfile.mkdtemp(prefix="work-", dir=self._base))
        try:
            sandbox.lower_integrity(work)
            sandbox.grant(self._sandbox.sid, work, "(OI)(CI)(M)")
            yield work
        finally:
            _remove_tree(work)

    def start(self, work, seconds):
        self._seconds = float(seconds)
        self._aborted = False
        _pid, handle = self._sandbox.start(_TEST_CHILD, [str(work)], str(work))
        return handle

    def wait(self, handle, cancelled=None):
        """Wait for one case; cancellation terminates the restricted job promptly."""
        deadline = time.monotonic() + max(0.001, self._seconds)
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return self._sandbox.wait(handle, 0)
            step_ms = max(1, min(50, int(remaining * 1000)))
            result = self._sandbox.wait(handle, step_ms, terminate_on_deadline=False)
            if result.get("state") != "running":
                return result
            if _cancel_requested(cancelled):
                self.abort()
                return self._sandbox.wait(handle, 5000)

    def abort(self):
        self._aborted = True
        if self._sandbox is not None:
            try:
                self._sandbox.terminate()
            except OSError:
                pass

    def stopped(self):
        return bool(self._aborted)

    def close(self):
        sandbox = self._sandbox
        self._sandbox = None
        if sandbox is not None:
            try:
                sandbox.close()
            except Exception:
                pass
        base = self._base
        self._base = None
        if base is not None:
            _remove_tree(base)


def _default_test_runner():
    return _ProjectTestRunner()


def _isolation_state() -> Dict[str, str]:
    """Whether the verified restricted process is usable here, and why."""
    try:
        from bandscope.agent import sandbox
    except Exception:
        return {"ok": False, "reason": "platform_not_supported",
                "detail": "the restricted process launcher needs Windows"}
    if not sandbox.available():
        return {"ok": False, "reason": "platform_not_supported",
                "detail": "the restricted process launcher needs Windows"}
    try:
        from bandscope.app.agent_worker import isolation_passed, verdict_path
    except Exception:
        return {"ok": False, "reason": "verification_missing",
                "detail": "no isolation verification verdict for this environment"}
    if isolation_passed():
        return {"ok": True, "reason": "verified", "detail": ""}
    try:
        data = json.loads(Path(verdict_path()).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {"ok": False, "reason": "verification_missing",
                "detail": "no isolation verification verdict for this environment"}
    if not isinstance(data, dict):
        return {"ok": False, "reason": "verification_mismatch",
                "detail": "the isolation verdict is not readable JSON"}
    return {"ok": False, "reason": "verification_mismatch",
            "detail": "the isolation verdict does not match this platform, Python or app version"}


# ---------------------------------------------------------------------------
# 合成自测声明解析
# ---------------------------------------------------------------------------
class _SelftestError(Exception):
    def __init__(self, message: str):
        super().__init__(message)
        self.message = str(message)


def _numeric_array(value, field: str, *, allow_empty: bool = True) -> np.ndarray:
    try:
        array = np.asarray(value, dtype=np.float64)
    except (TypeError, ValueError) as exc:
        raise _SelftestError(f"字段 {field} 不是数值数组。") from exc
    if array.dtype.kind not in "fiu":
        raise _SelftestError(f"字段 {field} 必须是数值数组。")
    if array.ndim > 4:
        raise _SelftestError(f"字段 {field} 的维数不能超过 4。")
    if not allow_empty and array.size == 0:
        raise _SelftestError(f"字段 {field} 不能为空。")
    if array.nbytes > SELFTEST_MAX_INPUT_BYTES:
        raise _SelftestError(f"字段 {field} 超过合成测试输入大小限制。")
    return np.array(array, dtype=np.float64, copy=True)


def _parse_selftest(raw: bytes, files: Mapping[str, bytes]) -> Dict[str, Any]:
    if len(raw) > SELFTEST_MAX_BYTES:
        raise _SelftestError("tests/selftest.json 超过大小限制。")
    try:
        payload = json.loads(raw.decode("utf-8-sig"))
    except (UnicodeDecodeError, ValueError) as exc:
        raise _SelftestError("tests/selftest.json 不是有效的 JSON。") from exc
    if not isinstance(payload, dict):
        raise _SelftestError("tests/selftest.json 顶层必须是对象。")
    schema = payload.get("schema", 1)
    if isinstance(schema, bool) or schema != 1:
        raise _SelftestError("tests/selftest.json 只支持 schema 1。")
    entry_raw = payload.get("entry", SELFTEST_DEFAULT_ENTRY)
    if not isinstance(entry_raw, str) or not entry_raw.strip():
        raise _SelftestError("entry 必须是工程内相对 .py 路径。")
    try:
        entry = validate_relative_path(entry_raw)
    except ProjectError as exc:
        raise _SelftestError(f"entry 不是合法的工程内相对路径：{exc.message}") from exc
    if not entry.lower().endswith(".py"):
        raise _SelftestError("entry 必须是 .py 文件。")
    if entry not in files:
        raise _SelftestError(f"找不到自测入口文件：{entry}")
    function = payload.get("function", "run")
    if not isinstance(function, str) or not function.isidentifier() or function.startswith("__"):
        raise _SelftestError("function 必须是有效的 Python 标识符。")
    timeout_raw = payload.get("timeout", SELFTEST_DEFAULT_TIMEOUT)
    if isinstance(timeout_raw, bool) or not isinstance(timeout_raw, (int, float)):
        raise _SelftestError("timeout 必须是 1~30 秒的数值。")
    timeout = float(timeout_raw)
    if not np.isfinite(timeout) or not 1.0 <= timeout <= SELFTEST_MAX_TIMEOUT:
        raise _SelftestError("timeout 必须在 1~30 秒之间。")
    raw_tests = payload.get("tests")
    if not isinstance(raw_tests, list) or not 1 <= len(raw_tests) <= SELFTEST_MAX_CASES:
        raise _SelftestError(f"tests 必须包含 1~{SELFTEST_MAX_CASES} 个用例。")
    cases: List[Dict[str, Any]] = []
    names = set()
    for index, item in enumerate(raw_tests):
        if not isinstance(item, dict):
            raise _SelftestError(f"第 {index + 1} 个测试用例必须是对象。")
        name_raw = item.get("name", f"case_{index + 1}")
        if not isinstance(name_raw, str) or not _CASE_NAME_RE.fullmatch(name_raw.strip()):
            raise _SelftestError(f"第 {index + 1} 个用例名称不合法（1~64 个字母、数字、下划线或连字符）。")
        name = name_raw.strip()
        if name in names:
            raise _SelftestError(f"测试用例名称重复：{name}")
        names.add(name)
        raw_inputs = item.get("inputs", {})
        if not isinstance(raw_inputs, dict) or len(raw_inputs) > SELFTEST_MAX_FIELDS:
            raise _SelftestError(f"用例 {name} 的 inputs 必须是最多 {SELFTEST_MAX_FIELDS} 项的数值对象。")
        inputs: Dict[str, np.ndarray] = {}
        total_bytes = 0
        for field, value in raw_inputs.items():
            if not isinstance(field, str) or not _FIELD_NAME_RE.fullmatch(field):
                raise _SelftestError(f"用例 {name} 的输入名称不合法：{field!r}")
            array = _numeric_array(value, f"{name}.inputs.{field}")
            total_bytes += array.nbytes
            inputs[field] = array
        if total_bytes > SELFTEST_MAX_INPUT_BYTES:
            raise _SelftestError(f"用例 {name} 的输入超过大小限制。")
        params = item.get("params", {})
        if params is None:
            params = {}
        if not isinstance(params, dict):
            raise _SelftestError(f"用例 {name} 的 params 必须是 JSON 对象。")
        try:
            encoded_params = json.dumps(params, ensure_ascii=False)
        except (TypeError, ValueError) as exc:
            raise _SelftestError(f"用例 {name} 的 params 不能序列化。") from exc
        if len(encoded_params.encode("utf-8")) > 64 * 1024:
            raise _SelftestError(f"用例 {name} 的 params 过大。")
        raw_expected = item.get("expected")
        if not isinstance(raw_expected, dict) or not raw_expected or len(raw_expected) > SELFTEST_MAX_FIELDS:
            raise _SelftestError(f"用例 {name} 的 expected 必须是 1~{SELFTEST_MAX_FIELDS} 项的数值对象。")
        expected: Dict[str, np.ndarray] = {}
        expected_bytes = 0
        for field, value in raw_expected.items():
            if not isinstance(field, str) or not _FIELD_NAME_RE.fullmatch(field):
                raise _SelftestError(f"用例 {name} 的期望字段名不合法：{field!r}")
            array = _numeric_array(value, f"{name}.expected.{field}")
            expected_bytes += array.nbytes
            expected[field] = array
        if expected_bytes > SELFTEST_MAX_INPUT_BYTES:
            raise _SelftestError(f"用例 {name} 的期望输出超过大小限制。")
        rtol = item.get("rtol", 1e-6)
        atol = item.get("atol", 1e-9)
        for label, value in (("rtol", rtol), ("atol", atol)):
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                raise _SelftestError(f"用例 {name} 的 {label} 必须是数值。")
            if not np.isfinite(float(value)) or not 0.0 <= float(value) <= 1.0:
                raise _SelftestError(f"用例 {name} 的 {label} 必须在 0~1 之间。")
        cases.append({
            "name": name,
            "inputs": inputs,
            "params": params,
            "expected": expected,
            "rtol": float(rtol),
            "atol": float(atol),
        })
    return {"entry": entry, "function": function, "timeout": timeout, "cases": cases}


def _read_child_json(work: Path, name: str) -> Optional[dict]:
    path = Path(work) / name
    try:
        if not path.is_file() or path.stat().st_size > 64 * 1024:
            return None
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return payload if isinstance(payload, dict) else None


def _case_result_spec(case: Mapping[str, Any]) -> ResultSpec:
    fields = []
    for name in sorted(case["expected"]):
        expected = case["expected"][name]
        fields.append(FieldSpec(
            name=str(name),
            shape=tuple(int(size) for size in expected.shape),
            dtype="float64",
            allow_nan=True,
        ))
    return ResultSpec(fields=tuple(fields))


def _compare_case(case: Mapping[str, Any], result_path: Path) -> Dict[str, Any]:
    from bandscope.agent.tools import Rejected

    spec = _case_result_spec(case)
    try:
        read_result(result_path, spec)
    except Rejected as exc:
        details = {key: value for key, value in dict(exc.details).items()}
        sample: Dict[str, Any] = {"sample": case["name"], "ok": False, "error_code": str(exc.code)}
        if details:
            sample["details"] = _json_safe(details)
        return sample
    try:
        with np.load(result_path, allow_pickle=False) as archive:
            values = {
                name: np.array(archive[name], dtype=np.float64)
                for name in case["expected"]
            }
    except Exception:
        return {"sample": case["name"], "ok": False, "error_code": "worker_output_unreadable"}
    differences: Dict[str, Any] = {}
    matched = True
    for name in sorted(case["expected"]):
        wanted = case["expected"][name]
        got = values[name]
        if wanted.shape != got.shape:
            differences[name] = {"matches": False, "shape": [int(s) for s in got.shape],
                                 "expected_shape": [int(s) for s in wanted.shape]}
            matched = False
            continue
        delta = np.abs(got - wanted)
        finite = delta[np.isfinite(delta)]
        ok = bool(np.allclose(got, wanted, rtol=case["rtol"], atol=case["atol"], equal_nan=True))
        matched = matched and ok
        differences[name] = {
            "matches": ok,
            "max_abs_difference": float(finite.max()) if finite.size else None,
        }
    return {"sample": case["name"], "ok": bool(matched), "differences": differences}


def _wait_selftest(runner, handle, cancelled=None):
    """Pass the cancellation probe when the runner supports it; keep simple fakes working."""
    if cancelled is None:
        return runner.wait(handle)
    try:
        parameters = inspect.signature(runner.wait).parameters
    except (TypeError, ValueError):
        parameters = {}
    if "cancelled" in parameters:
        return runner.wait(handle, cancelled=cancelled)
    return runner.wait(handle)


def _run_selftest_case(runner, case: Mapping[str, Any], *, entry: str, function: str,
                       files: Mapping[str, bytes], timeout: float,
                       roots: Sequence[str], cancelled=None) -> Dict[str, Any]:
    from bandscope.agent.tools import Rejected

    with runner.workdir() as work:
        work_path = Path(work)
        project_dir = work_path / "project"
        project_dir.mkdir(parents=True, exist_ok=True)
        for relative in sorted(files):
            target = project_dir / relative
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(files[relative])
        request = {
            "entry": entry,
            "function": function,
            "params": case["params"],
            "fields": sorted(case["expected"]),
        }
        (work_path / "request.json").write_text(
            json.dumps(request, ensure_ascii=False), encoding="utf-8"
        )
        np.savez(str(work_path / "input.npz"), **case["inputs"])
        try:
            handle = runner.start(work_path, timeout)
            outcome = _wait_selftest(runner, handle, cancelled)
        except Rejected:
            return {"sample": case["name"], "ok": False, "error_code": "isolation_unavailable"}
        if _cancel_requested(cancelled):
            return {"sample": case["name"], "ok": False, "error_code": "cancelled"}
        if not isinstance(outcome, Mapping):
            return {"sample": case["name"], "ok": False, "error_code": "worker_crashed"}
        state = str(outcome.get("state") or "exited")
        if state == "terminated":
            return {"sample": case["name"], "ok": False, "error_code": "timeout",
                    "seconds": float(timeout)}
        exit_code = int(outcome.get("exit_code", 1))
        if exit_code != 0:
            error = _read_child_json(work_path, "error.json")
            if error and error.get("type"):
                sample = {
                    "sample": case["name"],
                    "ok": False,
                    "error_code": "plugin_error",
                    "exception": _scrub(error.get("type"), roots, 64),
                    "message": _scrub(error.get("message"), roots + [str(work_path)], 200),
                }
                return sample
            contract = _read_child_json(work_path, "contract.json")
            if contract and contract.get("reason") in ("missing_entry", "missing_field"):
                sample = {"sample": case["name"], "ok": False,
                          "error_code": str(contract["reason"])}
                field = contract.get("field")
                if isinstance(field, str) and field.strip():
                    sample["field"] = _scrub(field, limit=64)
                return sample
            return {"sample": case["name"], "ok": False, "error_code": "worker_crashed",
                    "exit_code": exit_code}
        return _compare_case(case, work_path / "result.npz")


def _selftest_failure_detail(sample: Mapping[str, Any]) -> str:
    name = str(sample.get("sample") or "sample")
    code = str(sample.get("error_code") or "")
    if code == "plugin_error":
        exception = str(sample.get("exception") or "Error")
        message = str(sample.get("message") or "")
        text = f"{exception}: {message}" if message else exception
        return _scrub(f"用例 {name} 抛出 {text}", limit=220)
    if code == "timeout":
        return _scrub(f"用例 {name} 超时（{sample.get('seconds', '')} 秒）", limit=220)
    if code == "missing_field":
        field = sample.get("field")
        suffix = f"：{field}" if field else ""
        return _scrub(f"用例 {name} 返回值缺少字段{suffix}", limit=220)
    if code == "missing_entry":
        return _scrub(f"用例 {name} 找不到自测入口函数", limit=220)
    if code:
        details = sample.get("details")
        if isinstance(details, Mapping) and details:
            keys = "、".join(str(key) for key in list(details)[:4])
            return _scrub(f"用例 {name} 结果不符合约定（{code}：{keys}）", limit=220)
        return _scrub(f"用例 {name} 结果不符合约定（{code}）", limit=220)
    differences = sample.get("differences")
    if isinstance(differences, Mapping):
        bad = [key for key, value in differences.items()
               if isinstance(value, Mapping) and not value.get("matches")]
        if bad:
            return _scrub(f"用例 {name} 输出与期望不一致：{'、'.join(bad[:4])}", limit=220)
    return _scrub(f"用例 {name} 失败", limit=220)


@dataclass
class SelftestPlan:
    """已核对的自测执行计划：界面线程产出，后台线程只读执行。"""
    args: Mapping[str, Any]
    project_id: str
    version: str
    digest: str
    request_id: str
    base: Dict[str, Any]
    files: Mapping[str, bytes]
    declaration: Mapping[str, Any]
    roots: Sequence[str]


def run_selftest_cases(declaration: Mapping[str, Any], files: Mapping[str, bytes], *,
                       runner, roots: Sequence[str] = (), cancelled=None,
                       progress=None) -> Dict[str, Any]:
    """逐用例执行合成自测；不依赖界面线程或 Qt。取消时终止受限进程并停止。"""
    samples: List[Dict[str, Any]] = []
    cases = list(declaration["cases"])
    total = len(cases)
    ran_any = False
    launch_failed = False
    cancelled_flag = False
    try:
        _report_progress(progress, 0.0, f"准备运行 {total} 个合成测试用例")
        for index, case in enumerate(cases):
            if _cancel_requested(cancelled):
                cancelled_flag = True
                break
            _report_progress(progress, index / max(1, total),
                             f"用例 {index + 1}/{total}：{case['name']}")
            try:
                sample = _run_selftest_case(
                    runner,
                    case,
                    entry=declaration["entry"],
                    function=declaration["function"],
                    files=files,
                    timeout=declaration["timeout"],
                    roots=roots,
                    cancelled=cancelled,
                )
            except OSError as exc:
                sample = {"sample": case["name"], "ok": False,
                          "error_code": "isolation_unavailable",
                          "detail": type(exc).__name__}
                launch_failed = True
            except Exception as exc:
                sample = {"sample": case["name"], "ok": False,
                          "error_code": "worker_crashed",
                          "message": type(exc).__name__}
            if sample.get("error_code") == "cancelled":
                cancelled_flag = True
                samples.append(sample)
                break
            if sample.get("ok") or sample.get("error_code") != "isolation_unavailable":
                ran_any = True
            samples.append(sample)
            _report_progress(progress, (index + 1) / max(1, total),
                             f"已完成 {index + 1}/{total} 个用例")
            if sample.get("error_code") == "isolation_unavailable" and launch_failed:
                break
        if _cancel_requested(cancelled):
            cancelled_flag = True
    finally:
        try:
            runner.close()
        except Exception:
            pass
    return {
        "samples": samples,
        "ran_any": bool(ran_any),
        "launch_failed": bool(launch_failed),
        "cancelled": bool(cancelled_flag),
        "total": total,
    }


def execute_test_plan(plan: SelftestPlan, *, cancel_token=None, progress=None) -> Dict[str, Any]:
    """后台入口：创建受限运行器并执行计划中的全部用例。"""
    try:
        runner = _default_test_runner()
    except Exception as exc:
        return {
            "runner_error": type(exc).__name__,
            "samples": [],
            "ran_any": False,
            "launch_failed": True,
            "cancelled": False,
            "total": len(plan.declaration["cases"]),
        }
    return run_selftest_cases(
        plan.declaration, plan.files, runner=runner, roots=plan.roots,
        cancelled=cancel_token, progress=progress,
    )


# ---------------------------------------------------------------------------
# ProjectHost
# ---------------------------------------------------------------------------
def _locate_session(window):
    session = getattr(window, "plugin_session", None)
    if session is None:
        getter = getattr(window, "_plugin_session", None)
        if callable(getter):
            try:
                session = getter()
            except Exception:
                session = None
    return session


def _locate_manager(window, session):
    manager = getattr(session, "manager", None) if session is not None else None
    if manager is None:
        candidate = getattr(window, "plugin_manager", None)
        if candidate is None:
            getter = getattr(window, "_plugin_manager", None)
            if callable(getter):
                try:
                    candidate = getter()
                except Exception:
                    candidate = None
        manager = candidate
    return manager


class ProjectHost:
    """插件制作宿主门面：制作工具执行器、卡片数据、用户操作与已加载插件动作。"""

    def __init__(self, window):
        self.window = window
        self._closed = False
        self._session = _locate_session(window)
        self._manager = _locate_manager(window, self._session)
        manager_root = getattr(self._manager, "root", None) if self._manager is not None else None
        extension_root = Path(manager_root) if manager_root else None
        self._app_version = str(
            getattr(self._manager, "app_version", "") or APP_VERSION
        )
        self._store = ProjectStore(
            extension_root=extension_root,
            app_version=self._app_version,
        )
        #: 控制器与界面可读的仓库句柄（与内部仓库同一实例）。
        self.store = self._store
        self._trial = None
        self._trial_initialized = False
        self._test_results: Dict[str, Dict[str, str]] = {}
        self._requests: Dict[str, Tuple[str, dict]] = {}

    # ------------------------------------------------------------------ 基础
    def digest(self, project_id) -> str:
        """绑定的工程当前内容摘要（不存在时抛 ProjectError）。"""
        return self._store.digest(str(project_id or ""))

    def _roots(self, info: Optional[ProjectInfo] = None) -> List[str]:
        roots = [str(self._store.root)]
        if info is not None:
            roots.insert(0, str(info.path))
        return roots

    def _trial_manager(self):
        if not self._trial_initialized:
            self._trial_initialized = True
            session = self._session
            if session is not None and callable(getattr(session, "replace_instance", None)):
                try:
                    from bandscope.extensions.trial import TrialManager

                    self._trial = TrialManager(
                        session, self._store, app_version=self._app_version
                    )
                except Exception:
                    self._trial = None
        return self._trial

    @property
    def trials(self):
        """The trial manager shared with the plugin-management panel (None when unavailable)."""
        return self._trial_manager()

    def _trial_status(self, project_id: str):
        trial = self._trial_manager()
        if trial is None:
            return None
        try:
            return trial.status(project_id)
        except Exception:
            return None

    def _trial_summary(self, project_id: str, info: Optional[ProjectInfo] = None) -> Dict[str, Any]:
        status = self._trial_status(project_id)
        roots = self._roots(info)
        if status is None:
            return {
                "state": "idle",
                "version": "",
                "digest": "",
                "active": False,
                "retryable": False,
                "replaced_installed": False,
                "previous_version": "",
                "message": "",
                "last_error": "",
            }
        return {
            "state": str(status.state),
            "version": str(status.version or ""),
            "digest": str(status.digest or ""),
            "active": bool(status.active),
            "retryable": bool(status.retryable),
            "replaced_installed": bool(status.replaced_installed),
            "previous_version": str(status.previous_version or ""),
            "message": _scrub(status.message, roots, limit=240),
            "last_error": _scrub(status.last_error, roots, limit=240),
        }

    def trial_occupancy(self, project_id: str) -> Dict[str, Any]:
        """当前窗口该插件是否有正在运行的试用实例（供冲突协调判定）。"""
        key = str(project_id or "")
        trial = self._trial_manager()
        if trial is not None:
            query = getattr(trial, "occupancy", None)
            if callable(query):
                try:
                    data = query(key)
                    if isinstance(data, dict):
                        return data
                except Exception:
                    pass
        summary = self._trial_summary(key)
        state = str(summary.get("state") or "idle")
        return {"plugin_id": key, "state": state, "running": state == "running",
                "version": str(summary.get("version") or ""),
                "digest": str(summary.get("digest") or "")}

    def _request_digest(self, name: str, args: Mapping[str, Any]) -> str:
        payload = {str(key): value for key, value in args.items() if key != "request_id"}
        encoded = json.dumps(
            [name, payload], sort_keys=True, ensure_ascii=False, default=str
        ).encode("utf-8")
        return hashlib.sha256(encoded).hexdigest()

    def _request_guard(self, name: str, args: Mapping[str, Any], request_id) -> Optional[dict]:
        if not isinstance(request_id, str) or not request_id:
            return None
        hit = self._requests.get(request_id)
        if hit is None:
            return None
        digest, receipt = hit
        if digest == self._request_digest(name, args):
            copied = dict(receipt)
            copied["replayed"] = True
            return copied
        return failure(
            "request_conflict",
            project_id=str(args.get("project_id") or ""),
            version="",
            digest="",
            request_id=request_id,
            executed=False,
            next_action="request_id 只能用于重试完全相同的调用。",
        )

    def _remember_request(self, name: str, args: Mapping[str, Any], request_id, receipt: Mapping[str, Any]) -> None:
        if not isinstance(request_id, str) or not request_id:
            return
        if not isinstance(receipt, Mapping):
            return
        if not (receipt.get("ok") or receipt.get("executed") is True):
            return
        if len(self._requests) >= MAX_REQUEST_HISTORY:
            try:
                oldest = next(iter(self._requests))
                self._requests.pop(oldest, None)
            except StopIteration:
                pass
        self._requests[request_id] = (self._request_digest(name, args), dict(receipt))

    def _project_error_receipt(self, exc, *, project_id: str, info: Optional[ProjectInfo] = None,
                               executed: bool = False, error_code: str = "", **extra) -> dict:
        code = error_code or (exc.code if isinstance(exc, ProjectError) else
                              "build_failed" if isinstance(exc, BuildError) else
                              "plugin_error" if isinstance(exc, PluginError) else "operation_failed")
        if isinstance(exc, ProjectError):
            message = exc.message
        elif isinstance(exc, (BuildError, PluginError)):
            message = str(exc)
        else:
            message = type(exc).__name__
        receipt = failure(
            code,
            project_id=str(project_id or ""),
            version=str(info.version) if info is not None else "",
            digest=str(info.digest) if info is not None else "",
            executed=bool(executed),
            message=_scrub(message, self._roots(info), limit=300),
        )
        receipt.update(extra)
        return receipt

    def _summary(self, info: ProjectInfo) -> Dict[str, Any]:
        roots = self._roots(info)
        return {
            "id": info.plugin_id,
            "project_id": info.plugin_id,
            "name": info.name,
            "version": info.version,
            "description": info.description,
            "modified_at": float(info.modified_at),
            "modified": float(info.modified_at),
            "digest": info.digest,
            "complete": bool(info.complete),
            "installed": bool(info.installed_version),
            "installed_version": info.installed_version,
            "error": _scrub(info.error, roots, limit=200),
        }

    # ------------------------------------------------------------------ handlers
    def handlers(self) -> Dict[str, Callable[[dict], dict]]:
        return {
            "query_plugin_api": self._tool_query_plugin_api,
            "list_projects": self._tool_list_projects,
            "find_project": self._tool_find_project,
            "read_project_file": self._tool_read_project_file,
            "write_project_file": self._tool_write_project_file,
            "delete_project_file": self._tool_delete_project_file,
            "diff_project": self._tool_diff_project,
            "check_project": self._tool_check_project,
            "test_project": self._tool_test_project,
            "load_project": self._tool_load_project,
            "reload_project": self._tool_reload_project,
        }

    def plugin_handlers(self) -> Dict[str, Callable[[dict], dict]]:
        return {
            "list_plugin_actions": self._tool_list_plugin_actions,
            "describe_plugin_action": self._tool_describe_plugin_action,
            "run_plugin_action": self.run_plugin_action,
        }

    # ------------------------------------------------------------------ 只读 / 参考
    def _tool_query_plugin_api(self, args) -> dict:
        if not isinstance(args, dict):
            return _bounds_error("arguments 必须是对象。")
        query = args.get("query")
        section = args.get("section")
        if query is not None and not isinstance(query, str):
            return _bounds_error("query 必须是字符串。", field="query", expected="string")
        if section is not None and not isinstance(section, str):
            return _bounds_error("section 必须是字符串。", field="section", expected="string")
        query_text = str(query or "").strip()
        section_text = str(section or "").strip()
        if len(query_text) > 200:
            return _bounds_error("query 过长。", field="query", expected="最多 200 字符")
        if not query_text and not section_text:
            catalog = api_reference.catalog()
            return {
                "ok": True,
                "sections": catalog,
                "count": len(catalog),
                "hint": "提供 query 关键词或 section 章节 id/标题以获取详细说明与短范例；"
                        "接口 7 宿主三向切片见 section=axis_slices_v7。",
                "guide": AUTHORING_API_GUIDE,
            }
        results = api_reference.search(query_text or None, section_text or None)
        receipt: Dict[str, Any] = {
            "ok": True,
            "query": query_text,
            "section": section_text,
            "sections": results,
            "count": len(results),
            "guide": AUTHORING_API_GUIDE,
        }
        if not results:
            receipt["available"] = [item["id"] for item in api_reference.catalog()]
            receipt["message"] = "没有匹配的章节；可换关键词或使用 section 指定章节 id。"
        return receipt

    def _tool_list_projects(self, args) -> dict:
        try:
            infos = self._store.list()
        except ProjectError as exc:
            return self._project_error_receipt(exc, project_id="")
        items = [self._summary(info) for info in infos]
        return {"ok": True, "projects": items, "count": len(items)}

    def _tool_find_project(self, args) -> dict:
        if not isinstance(args, dict):
            return _bounds_error("arguments 必须是对象。")
        query = args.get("name")
        if not isinstance(query, str) or not query.strip():
            return _bounds_error("name 必须是非空字符串。", field="name", expected="事件工程名称或 id")
        query = query.strip()
        if len(query) > 120:
            return _bounds_error("name 过长。", field="name", expected="最多 120 字符")
        try:
            matches = self._store.find(query)
        except ProjectError as exc:
            return self._project_error_receipt(exc, project_id="")
        items = [self._summary(info) for info in matches]
        receipt: Dict[str, Any] = {
            "ok": True,
            "query": _scrub(query, roots=self._roots(), limit=120),
            "matches": items,
            "count": len(items),
        }
        if len(items) == 1:
            receipt["status"] = "found"
            receipt["selected"] = items[0]["project_id"]
            receipt["message"] = (
                f"唯一匹配：{items[0]['name']}（{items[0]['project_id']}，v{items[0]['version'] or '?'}）。"
            )
        elif len(items) > 1:
            receipt["status"] = "ambiguous"
            receipt["selected"] = ""
            receipt["message"] = (
                f"找到 {len(items)} 个匹配的作品，请根据 project_id、名称和安装状态选择。"
            )
        else:
            receipt["status"] = "not_found"
            receipt["selected"] = ""
            total = len(self._store.list())
            receipt["message"] = (
                f"制作目录中没有名称或 id 匹配「{_scrub(query, self._roots(), 60)}」的工程"
                f"（当前共有 {total} 个作品）；不会自动创建同名替代。"
            )
        return receipt

    # ------------------------------------------------------------------ 读写
    def _tool_read_project_file(self, args) -> dict:
        if not isinstance(args, dict):
            return _bounds_error("arguments 必须是对象。")
        project_id = args.get("project_id")
        path = args.get("path")
        if not isinstance(project_id, str) or not project_id.strip():
            return _bounds_error("project_id 必须是非空字符串。", field="project_id", expected="工程 id")
        if not isinstance(path, str) or not path.strip():
            return _bounds_error("path 必须是非空字符串。", field="path", expected="工程内相对路径")
        info: Optional[ProjectInfo] = None
        try:
            info = self._store.get(project_id)
            relative = validate_relative_path(path)
            data = self._store.read_bytes(info.plugin_id, relative)
        except ProjectError as exc:
            receipt = self._project_error_receipt(exc, project_id=project_id, info=info)
            receipt["path"] = _scrub(path, limit=200)
            return receipt
        try:
            text = data.decode("utf-8")
        except UnicodeDecodeError:
            receipt = failure(
                "binary",
                project_id=info.plugin_id,
                version=info.version,
                digest=info.digest,
                path=relative,
                executed=False,
                message="文件不是 UTF-8 文本，不能作为源码读取。",
            )
            return receipt
        file_digest = file_sha256(data)
        return {
            "ok": True,
            "project_id": info.plugin_id,
            "version": info.version,
            "digest": info.digest,
            "path": relative,
            "file_digest": file_digest,
            "baseline": file_digest,
            "size": int(len(data)),
            "content": text,
        }

    def _write_conflict_receipt(self, exc: ProjectError, info: ProjectInfo, *, path: str,
                                baseline, request_id: str = "") -> dict:
        differences = [
            {
                "path": change.path,
                "kind": change.kind,
                "base_digest": change.base_digest,
                "digest": change.digest,
            }
            for change in exc.differences
        ]
        try:
            current_digest = self._store.digest(info.plugin_id)
        except ProjectError:
            current_digest = info.digest
        diff_text, truncated = _clip_text(_scrub_paths(exc.diff, self._roots(info)), MAX_FILE_DIFF_CHARS)
        receipt = failure(
            "conflict",
            project_id=info.plugin_id,
            version=info.version,
            digest=current_digest,
            path=path,
            baseline=str(baseline or "")[:128],
            current_file_digest=(differences[0]["digest"] if differences else ""),
            differences=differences[:4],
            diff=diff_text,
            truncated=bool(truncated),
            executed=False,
            message=_scrub(exc.message, self._roots(info), limit=240),
            next_action="先读取当前文件与差异，再用最新基线摘要写入；不会静默覆盖。",
        )
        if request_id:
            receipt["request_id"] = request_id
        return receipt

    def _invalid_manifest_receipt(self, project_id: str, message: str,
                                  *, request_id: str = "") -> dict:
        text = _scrub(message, self._roots(), limit=300)
        receipt = failure(
            "invalid_manifest",
            project_id=str(project_id or ""),
            version="",
            digest="",
            path="plugin.json",
            executed=False,
            message=text,
            errors=[text],
            next_action="提供包含必填字段的标准 plugin.json 清单后重试创建。",
        )
        if request_id:
            receipt["request_id"] = request_id
        return receipt

    def _create_project_from_write(self, args, *, project_id: str, path: str,
                                   content: str, baseline: str, request_id: str,
                                   fix_of=None) -> dict:
        """工程不存在时，write_project_file(plugin.json, baseline="") 从标准清单建立工程。"""
        roots = self._roots()
        normalized_path = ""
        try:
            normalized_path = validate_relative_path(path)
        except ProjectError:
            normalized_path = ""
        if normalized_path != "plugin.json" or baseline != "":
            receipt = failure(
                "not_found",
                project_id=str(project_id),
                version="",
                digest="",
                path=_scrub(path, roots, limit=200),
                executed=False,
                message=(
                    f"找不到插件工程「{project_id}」；创建新工程需要 path=plugin.json 且 baseline 为空串。"
                ),
                next_action="新建工程时写入 path=plugin.json、标准插件清单 JSON 与 baseline=\"\"。",
                request_id=request_id,
            )
            return receipt
        try:
            pid = normalize_plugin_id(str(project_id))
        except PluginError as exc:
            receipt = failure(
                "invalid",
                project_id=str(project_id),
                version="",
                digest="",
                path="plugin.json",
                executed=False,
                message=_scrub(str(exc), roots, limit=240),
                request_id=request_id,
            )
            return receipt
        try:
            payload = json.loads(content)
        except ValueError as exc:
            detail = getattr(exc, "msg", None) or str(exc)
            return self._invalid_manifest_receipt(
                pid, f"plugin.json 不是有效的 JSON：{detail}", request_id=request_id
            )
        if not isinstance(payload, dict):
            return self._invalid_manifest_receipt(
                pid, "plugin.json 顶层必须是 JSON 对象。", request_id=request_id
            )
        try:
            manifest = PluginManifest.from_mapping(payload)
        except PluginError as exc:
            return self._invalid_manifest_receipt(
                pid, f"插件清单无效：{exc}", request_id=request_id
            )
        if manifest.plugin_id != pid:
            return self._invalid_manifest_receipt(
                pid,
                f"清单 id「{manifest.plugin_id}」与工程 id「{pid}」不一致。",
                request_id=request_id,
            )
        if not str(manifest.entry_object).isidentifier():
            return self._invalid_manifest_receipt(
                pid,
                f"入口对象不是有效标识符：{manifest.entry_object}",
                request_id=request_id,
            )
        try:
            manifest.check_compatibility(self._app_version)
        except PluginError as exc:
            return self._invalid_manifest_receipt(
                pid, f"插件清单与当前宿主不兼容：{exc}", request_id=request_id
            )
        try:
            info = self._store.create(pid, manifest=payload)
        except ProjectError as exc:
            if exc.code == "conflict":
                receipt = failure(
                    "conflict",
                    project_id=pid,
                    version="",
                    digest="",
                    path="plugin.json",
                    kind=str(exc.kind or "exists"),
                    executed=False,
                    message=_scrub(exc.message, roots, limit=240),
                    request_id=request_id,
                )
                return receipt
            if exc.code == "invalid":
                return self._invalid_manifest_receipt(pid, exc.message, request_id=request_id)
            receipt = self._project_error_receipt(exc, project_id=pid)
            receipt["path"] = "plugin.json"
            receipt["request_id"] = request_id
            return receipt
        try:
            file_digest = self._store.digest(pid, "plugin.json")
        except ProjectError:
            file_digest = ""
        try:
            revisions = self._store.revisions(pid)
            revision = int(revisions[-1].revision) if revisions else 1
        except ProjectError:
            revision = 1
        try:
            check = self._store.check(pid)
            check_payload = {
                "ok": bool(check.ok),
                "errors": [_scrub(item, self._roots(info), limit=200)
                           for item in check.errors[:MAX_ERRORS]],
            }
        except ProjectError:
            check_payload = None
        receipt: Dict[str, Any] = {
            "ok": True,
            "created": True,
            "project_id": info.plugin_id,
            "version": info.version,
            "digest": info.digest,
            "path": "plugin.json",
            "file_digest": file_digest,
            "baseline": file_digest,
            "revision": revision,
            "status": "ok",
            "request_id": request_id,
        }
        if fix_of:
            receipt["fix_of"] = str(fix_of)[:128]
        if check_payload is not None:
            receipt["check"] = check_payload
        self._remember_request("write_project_file", args, request_id, receipt)
        return receipt

    def _tool_write_project_file(self, args) -> dict:
        if not isinstance(args, dict):
            return _bounds_error("arguments 必须是对象。")
        project_id = args.get("project_id")
        path = args.get("path")
        content = args.get("content")
        baseline = args.get("baseline")
        request_id = args.get("request_id")
        fix_of = args.get("fix_of")
        for field, value in (("project_id", project_id), ("path", path), ("content", content),
                             ("request_id", request_id)):
            if not isinstance(value, str) or not value.strip():
                return _bounds_error(f"{field} 必须是非空字符串。", field=field, expected="string")
        if not isinstance(baseline, str):
            return _bounds_error("baseline 必须是字符串（新工程创建时为空串）。",
                                 field="baseline", expected="string")
        if fix_of is not None and not isinstance(fix_of, str):
            return _bounds_error("fix_of 必须是字符串。", field="fix_of", expected="string")
        guard = self._request_guard("write_project_file", args, request_id)
        if guard is not None:
            return guard
        info: Optional[ProjectInfo] = None
        try:
            info = self._store.get(project_id)
        except ProjectError as exc:
            if exc.code == "not_found":
                return self._create_project_from_write(
                    args,
                    project_id=project_id,
                    path=path,
                    content=content,
                    baseline=baseline,
                    request_id=request_id,
                    fix_of=fix_of,
                )
            receipt = self._project_error_receipt(exc, project_id=project_id, info=None)
            receipt["path"] = _scrub(path, self._roots(), limit=200)
            receipt["request_id"] = request_id
            return receipt
        try:
            result = self._store.write(
                info.plugin_id, path, content, baseline=baseline
            )
        except ProjectError as exc:
            if exc.code == "conflict" and exc.kind == "baseline" and info is not None:
                receipt = self._write_conflict_receipt(
                    exc, info, path=str(path), baseline=baseline, request_id=request_id
                )
                if fix_of:
                    receipt["fix_of"] = str(fix_of)[:128]
                return receipt
            receipt = self._project_error_receipt(exc, project_id=project_id, info=info)
            receipt["path"] = _scrub(path, self._roots(info), limit=200)
            receipt["request_id"] = request_id
            return receipt
        out_info = result.info
        try:
            check = self._store.check(info.plugin_id)
            check_payload = {
                "ok": bool(check.ok),
                "errors": [_scrub(item, self._roots(out_info), limit=200)
                           for item in check.errors[:MAX_ERRORS]],
            }
        except ProjectError:
            check_payload = None
        receipt: Dict[str, Any] = {
            "ok": True,
            "project_id": out_info.plugin_id,
            "version": out_info.version,
            "digest": result.info.digest or result.project_digest,
            "path": result.path,
            "file_digest": result.file_digest,
            "baseline": result.file_digest,
            "revision": int(result.revision),
            "status": "ok",
            "request_id": request_id,
        }
        if fix_of:
            receipt["fix_of"] = str(fix_of)[:128]
        if check_payload is not None:
            receipt["check"] = check_payload
        self._remember_request("write_project_file", args, request_id, receipt)
        return receipt

    def _tool_delete_project_file(self, args) -> dict:
        if not isinstance(args, dict):
            return _bounds_error("arguments 必须是对象。")
        project_id = args.get("project_id")
        path = args.get("path")
        request_id = args.get("request_id")
        baseline = args.get("baseline")
        for field, value in (("project_id", project_id), ("path", path),
                             ("request_id", request_id)):
            if not isinstance(value, str) or not value.strip():
                return _bounds_error(f"{field} 必须是非空字符串。", field=field, expected="string")
        if baseline is not None and not isinstance(baseline, str):
            return _bounds_error("baseline 必须是字符串。", field="baseline", expected="string")
        guard = self._request_guard("delete_project_file", args, request_id)
        if guard is not None:
            return guard
        info: Optional[ProjectInfo] = None
        try:
            info = self._store.get(project_id)
            result = self._store.delete_file(
                info.plugin_id, path, baseline=baseline
            )
        except ProjectError as exc:
            if exc.code == "conflict" and exc.kind == "baseline" and info is not None:
                return self._write_conflict_receipt(
                    exc, info, path=str(path), baseline=baseline, request_id=request_id
                )
            receipt = self._project_error_receipt(exc, project_id=project_id, info=info)
            receipt["path"] = _scrub(path, self._roots(info), limit=200)
            receipt["request_id"] = request_id
            return receipt
        out_info = result.info
        receipt = {
            "ok": True,
            "project_id": out_info.plugin_id,
            "version": out_info.version,
            "digest": result.info.digest or result.project_digest,
            "path": result.path,
            "deleted": True,
            "file_digest": "",
            "revision": int(result.revision),
            "status": "ok",
            "request_id": request_id,
        }
        self._remember_request("delete_project_file", args, request_id, receipt)
        return receipt

    def fork_draft(self, project_id, *, path: str = "", baseline=None, tool: str = "") -> dict:
        """把当前工程完整复制成独立草稿（新工程 id），绝不覆盖原工程。"""
        source_id = str(project_id or "").strip()
        try:
            info = self._store.get(source_id)
            files = self._store.read_files(source_id)
        except ProjectError as exc:
            return self._project_error_receipt(exc, project_id=source_id, info=None)
        raw_manifest = files.get("plugin.json")
        try:
            if raw_manifest is None:
                raise ValueError("missing plugin.json")
            payload = json.loads(raw_manifest.decode("utf-8-sig"))
            if not isinstance(payload, dict):
                raise ValueError("manifest must be an object")
        except Exception:
            return failure(
                "invalid",
                project_id=source_id,
                executed=False,
                message="插件工程清单无效，无法另存为独立草稿。",
                next_action="先修复 plugin.json，再继续修改工程。",
            )
        base = source_id[:40].rstrip("-_") or "plugin"
        used = set()
        try:
            used = {str(item.plugin_id) for item in self._store.list()}
        except Exception:
            pass
        candidate = ""
        for index in range(1, 1000):
            suffix = "_draft" if index == 1 else "_draft" + str(index)
            probe = base[:48 - len(suffix)] + suffix
            try:
                probe = normalize_plugin_id(probe)
            except PluginError:
                continue
            if probe in used:
                continue
            try:
                self._store.get(probe)
            except ProjectError as exc:
                if exc.code == "not_found":
                    candidate = probe
                    break
                continue
            except Exception:
                continue
        if not candidate:
            return failure(
                "conflict",
                project_id=source_id,
                executed=False,
                message="暂时无法为这个插件生成独立草稿名称。",
                next_action="请先整理已有草稿后再继续。",
            )
        draft_payload = dict(payload)
        draft_payload["id"] = candidate
        old_name = str(payload.get("name") or source_id)
        if not old_name.endswith("（草稿）"):
            draft_payload["name"] = (old_name + "（草稿）")[:80]
        copy_files = {key: bytes(value) for key, value in files.items() if key != "plugin.json"}
        try:
            created = self._store.create(candidate, manifest=draft_payload, files=copy_files)
        except ProjectError as exc:
            receipt = self._project_error_receipt(exc, project_id=source_id, info=info)
            receipt["message"] = "另存独立草稿失败：" + str(receipt.get("message") or "")
            return receipt
        new_baseline = baseline
        if path:
            try:
                new_baseline = file_sha256(self._store.read_bytes(candidate, path))
            except Exception:
                new_baseline = ""
        return {
            "ok": True,
            "draft": True,
            "project_id": created.plugin_id,
            "source_project_id": source_id,
            "name": created.name,
            "version": created.version,
            "digest": created.digest,
            "path": str(path or ""),
            "baseline": new_baseline,
            "status": "draft",
            "tool": str(tool or ""),
            "summary": "已另存为独立草稿「" + created.name + "」。",
        }

    # ------------------------------------------------------------------ 差异 / 检查
    def _diff_payload(self, info: ProjectInfo, path_filter: str = "") -> Dict[str, Any]:
        revisions = self._store.revisions(info.plugin_id)
        working = info.digest
        base: Any = None
        for revision in reversed(revisions):
            if revision.ok and revision.digest != working:
                base = int(revision.revision)
                break
        if base is None:
            if revisions and revisions[-1].ok and revisions[-1].digest == working:
                base = int(revisions[-1].revision)
            else:
                base = "previous"
        diff = self._store.diff(info.plugin_id, base=base, target="working")
        changes = list(diff.changes)
        filtered = False
        if path_filter:
            changes = [change for change in changes if change.path == path_filter]
            filtered = True
        parts: List[str] = []
        total = 0
        truncated = False
        change_items: List[Dict[str, Any]] = []
        for change in changes:
            change_items.append({
                "path": change.path,
                "kind": change.kind,
                "base_digest": change.base_digest,
                "digest": change.digest,
            })
            text, cut = _clip_text(
                _scrub_paths(change.diff, self._roots(info)), MAX_FILE_DIFF_CHARS
            )
            truncated = truncated or cut
            if total + len(text) > MAX_DIFF_CHARS:
                remaining = max(0, MAX_DIFF_CHARS - total)
                if remaining > 0:
                    piece, _ = _clip_text(text, remaining)
                    parts.append(piece)
                truncated = True
                total = MAX_DIFF_CHARS
                continue
            parts.append(text)
            total += len(text)
        return {
            "base": diff.base,
            "target": diff.target,
            "base_digest": diff.base_digest,
            "target_digest": diff.target_digest,
            "identical": not changes,
            "changes": change_items,
            "diff": "\n".join(part for part in parts if part),
            "truncated": bool(truncated),
            "filtered": bool(filtered),
        }

    def _tool_diff_project(self, args) -> dict:
        if not isinstance(args, dict):
            return _bounds_error("arguments 必须是对象。")
        project_id = args.get("project_id")
        path = args.get("path")
        if not isinstance(project_id, str) or not project_id.strip():
            return _bounds_error("project_id 必须是非空字符串。", field="project_id", expected="工程 id")
        if path is not None and (not isinstance(path, str) or not path.strip()):
            return _bounds_error("path 必须是非空字符串。", field="path", expected="工程内相对路径")
        info: Optional[ProjectInfo] = None
        try:
            info = self._store.get(project_id)
            relative = validate_relative_path(path) if path else ""
            payload = self._diff_payload(info, relative)
        except ProjectError as exc:
            return self._project_error_receipt(exc, project_id=project_id, info=info)
        receipt: Dict[str, Any] = {
            "ok": True,
            "project_id": info.plugin_id,
            "version": info.version,
            "digest": info.digest,
        }
        receipt.update(payload)
        if path:
            receipt["path"] = relative
        if payload["identical"]:
            receipt["message"] = (
                "该文件与上次成功修订没有差异。" if path else "当前内容与上次成功修订没有差异。"
            )
        return receipt

    def _check_payload(self, info: ProjectInfo) -> Tuple[dict, bool]:
        check = self._store.check(info.plugin_id)
        roots = self._roots(info)
        version = check.manifest.version if check.manifest is not None else info.version
        digest = check.digest or info.digest
        errors = [_scrub(item, roots, limit=200) for item in check.errors[:MAX_ERRORS]]
        warnings = [_scrub(item, roots, limit=200) for item in check.warnings[:MAX_ERRORS]]
        if not check.ok:
            receipt = failure(
                "check_failed",
                project_id=info.plugin_id,
                version=version,
                digest=digest,
                status="failed",
                passed=False,
                errors=errors,
                warnings=warnings,
                complete=bool(check.complete),
                executed=False,
                message=errors[0] if errors else "工程静态检查未通过。",
                next_action="修复上述问题后再检查或加载。",
            )
            return receipt, False
        return {
            "ok": True,
            "project_id": info.plugin_id,
            "version": version,
            "digest": digest,
            "status": "passed",
            "passed": True,
            "errors": [],
            "warnings": warnings,
            "complete": bool(check.complete),
        }, True

    def _tool_check_project(self, args) -> dict:
        if not isinstance(args, dict):
            return _bounds_error("arguments 必须是对象。")
        project_id = args.get("project_id")
        if not isinstance(project_id, str) or not project_id.strip():
            return _bounds_error("project_id 必须是非空字符串。", field="project_id", expected="工程 id")
        info: Optional[ProjectInfo] = None
        try:
            info = self._store.get(project_id)
            receipt, _ok = self._check_payload(info)
        except ProjectError as exc:
            return self._project_error_receipt(exc, project_id=project_id, info=info)
        return receipt

    # ------------------------------------------------------------------ 合成自测
    def _record_test(self, project_id: str, digest: str, state: str, detail: str) -> None:
        if len(self._test_results) >= 512 and project_id not in self._test_results:
            try:
                self._test_results.pop(next(iter(self._test_results)), None)
            except StopIteration:
                pass
        self._test_results[project_id] = {
            "digest": str(digest),
            "state": str(state),
            "detail": _scrub(detail, self._roots(), limit=240),
        }

    def _tool_test_project(self, args) -> dict:
        receipt, plan = self.prepare_test_project(args)
        if receipt is not None:
            return receipt
        outcome = self.run_test_project_cases(plan)
        return self.finish_test_project(plan, outcome)

    def prepare_test_project(self, args):
        """界面线程：校验、静态检查、解析声明并核对受限环境；返回 (提前回执, 计划)。"""
        if not isinstance(args, dict):
            return _bounds_error("arguments 必须是对象。"), None
        project_id = args.get("project_id")
        request_id = args.get("request_id")
        if not isinstance(project_id, str) or not project_id.strip():
            return _bounds_error("project_id 必须是非空字符串。", field="project_id", expected="工程 id"), None
        if request_id is not None and not isinstance(request_id, str):
            return _bounds_error("request_id 必须是字符串。", field="request_id", expected="string"), None
        guard = self._request_guard("test_project", args, request_id)
        if guard is not None:
            return guard, None
        info: Optional[ProjectInfo] = None
        try:
            info = self._store.get(project_id)
        except ProjectError as exc:
            receipt = self._project_error_receipt(exc, project_id=project_id, info=info)
            receipt["request_id"] = request_id or ""
            return receipt, None
        roots = self._roots(info)
        check_receipt, ok = self._check_payload(info)
        if not ok:
            check_receipt["request_id"] = request_id or ""
            return check_receipt, None
        pid = info.plugin_id
        version = info.version
        digest = info.digest
        base: Dict[str, Any] = {
            "project_id": pid,
            "version": version,
            "digest": digest,
        }
        if request_id:
            base["request_id"] = request_id
        try:
            files = self._store.read_files(pid)
        except ProjectError as exc:
            receipt = self._project_error_receipt(exc, project_id=pid, info=info)
            receipt["request_id"] = request_id or ""
            return receipt, None
        raw_declaration = files.get(SELFTEST_DECLARATION)
        if raw_declaration is None:
            detail = (
                "未声明数值测试（tests/selftest.json）；已完成静态检查："
                "清单、入口、Python 语法、路径与链接、依赖与宿主兼容性。"
            )
            self._record_test(pid, digest, "not_run", detail)
            receipt = {
                "ok": True,
                **base,
                "status": "not_run",
                "state": "not_run",
                "passed": False,
                "executed": False,
                "detail": detail,
                "checks": [{"name": "static_check", "ok": True}],
                "samples": [],
            }
            return receipt, None
        try:
            declaration = _parse_selftest(raw_declaration, files)
        except _SelftestError as exc:
            detail = _scrub(exc.message, roots, limit=240)
            self._record_test(pid, digest, "failed", detail)
            receipt = failure(
                "invalid_selftest",
                **base,
                status="failed",
                state="failed",
                passed=False,
                executed=False,
                detail=detail,
                message=detail,
                next_action="按 project_selftest 约定修正 tests/selftest.json 或入口文件后重试。",
            )
            self._remember_request("test_project", args, request_id, receipt)
            return receipt, None
        isolation = _isolation_state()
        if not isolation.get("ok"):
            reason = str(isolation.get("reason") or "verification_missing")
            detail = f"未运行：受限测试环境不可用（{reason}）。不会改用普通 Python 进程。"
            self._record_test(pid, digest, "not_run", detail)
            receipt = failure(
                "isolation_unavailable",
                **base,
                status="not_run",
                state="not_run",
                passed=False,
                executed=False,
                reason=reason,
                detail=_scrub(isolation.get("detail") or "", roots, limit=200),
                message=detail,
                next_action="当前环境的受限测试运行不可用或未通过验证，不会改用普通 Python 进程。",
            )
            self._remember_request("test_project", args, request_id, receipt)
            return receipt, None
        plan = SelftestPlan(
            args=dict(args),
            project_id=pid,
            version=version,
            digest=digest,
            request_id=request_id or "",
            base=base,
            files=files,
            declaration=declaration,
            roots=list(roots),
        )
        return None, plan

    def run_test_project_cases(self, plan: SelftestPlan, *, cancel_token=None,
                               progress=None) -> Dict[str, Any]:
        """后台线程入口：只使用已核对计划，不访问界面状态或 Qt。"""
        return execute_test_plan(plan, cancel_token=cancel_token, progress=progress)

    def finish_test_project(self, plan: SelftestPlan, outcome: Mapping[str, Any]) -> dict:
        """界面线程：汇总结果、记录卡片状态并生成回执。"""
        pid, digest = plan.project_id, plan.digest
        base = dict(plan.base)
        if outcome.get("runner_error"):
            reason = "launch_failed"
            detail = f"未运行：无法创建受限测试进程（{outcome['runner_error']}）。"
            self._record_test(pid, digest, "not_run", detail)
            receipt = failure(
                "isolation_unavailable",
                **base,
                status="not_run",
                state="not_run",
                passed=False,
                executed=False,
                reason=reason,
                message=detail,
                next_action="当前环境的受限测试运行不可用，不会改用普通 Python 进程。",
            )
            self._remember_request("test_project", plan.args, plan.request_id, receipt)
            return receipt
        samples = list(outcome.get("samples") or [])
        if outcome.get("cancelled"):
            detail = "测试已取消；未完成的结果已丢弃。"
            self._record_test(pid, digest, "not_run", detail)
            receipt = failure(
                "cancelled",
                **base,
                status="cancelled",
                state="cancelled",
                passed=False,
                executed=bool(outcome.get("ran_any") or samples),
                samples=_json_safe(samples),
                detail=detail,
                message=detail,
                next_action="需要时重新发起测试。",
            )
            return receipt
        if not outcome.get("ran_any"):
            reason = "launch_failed"
            detail = "未运行：受限测试进程无法启动。不会改用普通 Python 进程。"
            self._record_test(pid, digest, "not_run", detail)
            receipt = failure(
                "isolation_unavailable",
                **base,
                status="not_run",
                state="not_run",
                passed=False,
                executed=False,
                reason=reason,
                message=detail,
                samples=samples,
                next_action="当前环境的受限测试运行不可用，不会改用普通 Python 进程。",
            )
            self._remember_request("test_project", plan.args, plan.request_id, receipt)
            return receipt
        passed = all(bool(item.get("ok")) for item in samples) and len(samples) == len(plan.declaration["cases"])
        if passed:
            detail = f"已通过 {len(samples)}/{len(plan.declaration['cases'])} 个合成测试用例。"
            self._record_test(pid, digest, "passed", detail)
            receipt = {
                "ok": True,
                **base,
                "status": "passed",
                "state": "passed",
                "passed": True,
                "executed": True,
                "samples": _json_safe(samples),
                "detail": detail,
            }
            self._remember_request("test_project", plan.args, plan.request_id, receipt)
            return receipt
        failed_sample = next((item for item in samples if not item.get("ok")), {})
        detail = _selftest_failure_detail(failed_sample)
        self._record_test(pid, digest, "failed", detail)
        receipt = failure(
            "test_failed",
            **base,
            status="failed",
            state="failed",
            passed=False,
            executed=True,
            samples=_json_safe(samples),
            detail=detail,
            message=detail,
            next_action="根据失败用例修改工程，重新检查后再测试。",
        )
        self._remember_request("test_project", plan.args, plan.request_id, receipt)
        return receipt

    # ------------------------------------------------------------------ 加载 / 重载
    def _trial_result_receipt(self, result, *, info: ProjectInfo, version: str, digest: str,
                              request_id: str = "", failure_code: str = "load_failed",
                              action: str = "", card_id: str = "",
                              confirm_reason: str = "") -> dict:
        roots = self._roots(info)
        summary = self._trial_summary(info.plugin_id, info)
        active = summary.get("state") == "running"
        base: Dict[str, Any] = {
            "project_id": info.plugin_id,
            "version": version,
            "digest": digest,
        }
        if action:
            base["action"] = action
        if card_id:
            base["card_id"] = card_id
        if request_id:
            base["request_id"] = request_id
        state = str(getattr(result, "state", "") or "")
        message = _scrub(getattr(result, "message", ""), roots, limit=260)
        base["trial"] = summary
        if state in ("loaded", "reloaded", "restored"):
            receipt = {
                "ok": True,
                **base,
                "status": state,
                "trial_state": state,
                "state": summary.get("state", "running"),
                "active": bool(active),
                "active_version": str(getattr(result, "active_version", "") or summary.get("version", "")),
                "active_digest": str(getattr(result, "digest", "") or summary.get("digest", "")),
                "message": message,
            }
            return receipt
        if state == "ended":
            receipt = {
                "ok": True,
                **base,
                "status": "not_loaded",
                "trial_state": "ended",
                "state": summary.get("state", "idle"),
                "active": False,
                "active_version": "",
                "active_digest": "",
                "message": message,
            }
            return receipt
        if state == "rolled_back":
            receipt = failure(
                failure_code,
                **base,
                status="failed",
                trial_state="rolled_back",
                state=summary.get("state", "not_running"),
                active=bool(active),
                active_version=summary.get("version", ""),
                active_digest=summary.get("digest", ""),
                restored_previous=True,
                retryable=True,
                executed=True,
                message=message,
                next_action="新版本加载失败，已恢复上一版；修复后重新检查并重载。",
            )
            return receipt
        if state == "failed":
            receipt = failure(
                failure_code,
                **base,
                status="failed",
                trial_state="failed",
                state=summary.get("state", "not_running"),
                active=bool(active),
                active_version=summary.get("version", "") if active else "",
                active_digest=summary.get("digest", "") if active else "",
                restored_previous=bool(getattr(result, "restored_previous", False)),
                retryable=bool(getattr(result, "retryable", True)),
                executed=True,
                message=message,
                next_action=(
                    "上一版继续运行；修复后重新检查并重载。"
                    if active else
                    "插件当前未运行；修复并重新检查后重试。"
                ),
            )
            if not active:
                receipt["retry"] = {
                    "tool": "reload_project" if summary.get("state") != "idle" else "load_project",
                    "project_id": info.plugin_id,
                }
            return receipt
        if state == "rejected":
            code = confirm_reason or "rejected"
            receipt = failure(
                code,
                **base,
                status="failed",
                trial_state="rejected",
                state=summary.get("state", "idle"),
                active=bool(active),
                active_version=summary.get("version", "") if active else "",
                active_digest=summary.get("digest", "") if active else "",
                retryable=bool(getattr(result, "retryable", False)),
                executed=False,
                message=message,
                next_action="核对工程内容与试用状态后重试。",
            )
            return receipt
        if state == "timeout":
            receipt = failure(
                "timeout",
                **base,
                status="failed",
                trial_state="timeout",
                state=summary.get("state", "not_running"),
                active=bool(active),
                active_version=summary.get("version", "") if active else "",
                active_digest=summary.get("digest", "") if active else "",
                retryable=bool(getattr(result, "retryable", True)),
                executed=True,
                message=message,
                next_action="等待旧实例释放超时；稍后重试。",
            )
            if not active:
                receipt["retry"] = {
                    "tool": "reload_project" if summary.get("state") != "idle" else "load_project",
                    "project_id": info.plugin_id,
                }
            return receipt
        receipt = failure(
            failure_code,
            **base,
            status="failed",
            trial_state=state or "failed",
            state=summary.get("state", "idle"),
            executed=False,
            message=message or "热加载未完成。",
        )
        return receipt

    def _load_or_reload(self, args, mode: str) -> dict:
        tool_name = "load_project" if mode == "load" else "reload_project"
        if not isinstance(args, dict):
            return _bounds_error("arguments 必须是对象。")
        project_id = args.get("project_id")
        request_id = args.get("request_id")
        if not isinstance(project_id, str) or not project_id.strip():
            return _bounds_error("project_id 必须是非空字符串。", field="project_id", expected="工程 id")
        if request_id is not None and not isinstance(request_id, str):
            return _bounds_error("request_id 必须是字符串。", field="request_id", expected="string")
        guard = self._request_guard(tool_name, args, request_id)
        if guard is not None:
            return guard
        info: Optional[ProjectInfo] = None
        try:
            info = self._store.get(project_id)
        except ProjectError as exc:
            receipt = self._project_error_receipt(exc, project_id=project_id, info=info)
            if request_id:
                receipt["request_id"] = request_id
            return receipt
        roots = self._roots(info)
        check = self._store.check(info.plugin_id)
        version = check.manifest.version if check.manifest is not None else info.version
        digest = check.digest or info.digest
        if not check.ok:
            receipt = failure(
                "check_failed",
                project_id=info.plugin_id,
                version=version,
                digest=digest,
                status="failed",
                state="failed",
                passed=False,
                errors=[_scrub(item, roots, limit=200) for item in check.errors[:MAX_ERRORS]],
                complete=bool(check.complete),
                executed=False,
                message="工程静态检查未通过，未加载。",
                next_action="先修复检查错误并重新检查。",
            )
            if request_id:
                receipt["request_id"] = request_id
            return receipt
        trial = self._trial_manager()
        if trial is None:
            receipt = failure(
                "trial_unavailable",
                project_id=info.plugin_id,
                version=version,
                digest=digest,
                executed=False,
                status="not_loaded",
                state="idle",
                message="当前窗口没有可用的插件会话，不能热加载。",
            )
            if request_id:
                receipt["request_id"] = request_id
            return receipt
        status = self._trial_status(info.plugin_id)
        trial_state = str(status.state) if status is not None else "idle"
        if mode == "load" and trial_state == "running":
            receipt = failure(
                "already_loaded",
                project_id=info.plugin_id,
                version=version,
                digest=digest,
                status="loaded",
                trial_state="running",
                state="running",
                active_version=str(status.version or ""),
                active_digest=str(status.digest or ""),
                executed=False,
                message="该工程已在本窗口热加载；修改后请使用 reload_project，或先结束试用。",
                next_action="使用 reload_project 重载，或先结束试用。",
            )
            if request_id:
                receipt["request_id"] = request_id
            return receipt
        if mode == "reload" and trial_state == "idle":
            receipt = failure(
                "not_loaded",
                project_id=info.plugin_id,
                version=version,
                digest=digest,
                status="not_loaded",
                trial_state="idle",
                state="idle",
                executed=False,
                message="该工程当前没有试用记录；请先使用 load_project。",
                next_action="使用 load_project 首次加载。",
            )
            if request_id:
                receipt["request_id"] = request_id
            return receipt
        confirm_info = {"reason": ""}

        def _confirm(revision) -> bool:
            try:
                current = self._store.digest(info.plugin_id)
            except ProjectError:
                confirm_info["reason"] = "digest_changed"
                return False
            revision_digest = str(getattr(revision, "digest", "") or "")
            if revision_digest != digest or current != digest:
                confirm_info["reason"] = "digest_changed"
                return False
            return True

        try:
            if mode == "load":
                result = trial.load(info.plugin_id, confirm=_confirm)
            else:
                result = trial.reload(info.plugin_id, confirm=_confirm)
        except Exception as exc:
            receipt = failure(
                "load_failed",
                project_id=info.plugin_id,
                version=version,
                digest=digest,
                status="failed",
                state=(self._trial_summary(info.plugin_id, info).get("state") or "not_running"),
                executed=False,
                retryable=True,
                message=_scrub(f"热加载出错：{type(exc).__name__}", roots, limit=200),
                next_action="重试或检查插件会话状态。",
            )
            if request_id:
                receipt["request_id"] = request_id
            return receipt
        confirm_reason = confirm_info["reason"]
        if confirm_reason == "digest_changed":
            result_message = "工程内容在检查后发生变化，请重新检查后再加载。"
            result = type("_Rejected", (), {
                "state": "rejected", "message": result_message, "version": version,
                "digest": digest, "active_version": "", "restored_previous": False,
                "retryable": True,
            })()
        receipt = self._trial_result_receipt(
            result,
            info=info,
            version=version,
            digest=digest,
            request_id=request_id or "",
            failure_code="load_failed",
            confirm_reason=confirm_reason,
        )
        self._remember_request(tool_name, args, request_id, receipt)
        return receipt

    def _tool_load_project(self, args) -> dict:
        return self._load_or_reload(args, "load")

    def _tool_reload_project(self, args) -> dict:
        return self._load_or_reload(args, "reload")

    # ------------------------------------------------------------------ 卡片 / 最近作品
    def _needs_update(self, info: ProjectInfo) -> bool:
        installed = str(info.installed_version or "")
        if not installed:
            return False
        if installed != str(info.version or ""):
            return True
        record = None
        try:
            record = self._store.installed_build_record(info.plugin_id)
        except ProjectError:
            record = None
        if isinstance(record, dict) and record.get("fingerprint"):
            try:
                from bandscope.extensions import packaging

                files = self._store.read_files(info.plugin_id)
                selected = packaging._select_packaged_files(files)
                fingerprint = content_fingerprint(selected)
                return str(record.get("fingerprint")) != fingerprint
            except Exception:
                return True
        return False

    def _test_state(self, info: ProjectInfo) -> Dict[str, str]:
        stored = self._test_results.get(info.plugin_id)
        if not isinstance(stored, dict) or stored.get("digest") != info.digest:
            return {"state": "not_run", "detail": "当前版本尚未运行合成测试。"}
        state = str(stored.get("state") or "not_run")
        if state not in ("passed", "failed", "not_run"):
            state = "not_run"
        return {"state": state, "detail": str(stored.get("detail") or "")[:240]}

    def card_data(self, project_id) -> Optional[dict]:
        try:
            info = self._store.get(str(project_id or ""))
        except (ProjectError, Exception):
            return None
        summary = self._trial_summary(info.plugin_id, info)
        if summary["state"] == "running":
            status = "loaded"
        elif summary["state"] == "not_running":
            status = "failed"
        else:
            status = "not_loaded"
        installed = str(info.installed_version or "")
        trial_version = str(summary.get("version") or "") if summary["state"] == "running" else ""
        next_version = installed if installed else str(info.version or "")
        can_install = bool(info.complete and not installed)
        can_update = bool(info.complete and installed and self._needs_update(info))
        actions: List[str] = []
        if status == "loaded":
            actions.append("open")
        if info.complete:
            if can_install or can_update:
                actions.append("install")
            actions.append("export")
        actions.extend(["source", "diff", "open_dir", "folder"])
        if summary["state"] != "idle":
            actions.append("reload")
        if status == "loaded" and summary.get("previous_version"):
            actions.extend(["restore_previous", "restore"])
        if summary["state"] != "idle":
            actions.append("end_trial")
        return {
            "project_id": info.plugin_id,
            "name": info.name,
            "version": info.version,
            "description": info.description,
            "digest": info.digest,
            "status": status,
            "test": self._test_state(info),
            "installed_version": installed,
            "trial_version": trial_version,
            "next_version": next_version,
            "can_install": can_install,
            "can_update": can_update,
            "actions": actions,
        }

    def recent(self, limit=8) -> List[Dict[str, Any]]:
        try:
            count = int(limit)
        except (TypeError, ValueError):
            count = 8
        if count <= 0:
            return []
        count = min(count, 50)
        try:
            infos = self._store.list()
        except Exception:
            return []
        return [
            {
                "project_id": info.plugin_id,
                "name": info.name,
                "version": info.version,
                "modified": float(info.modified_at),
                "installed_version": info.installed_version,
                "complete": bool(info.complete),
            }
            for info in infos[:count]
        ]

    def describe(self, project_id) -> Optional[Dict[str, Any]]:
        try:
            info = self._store.get(str(project_id or ""))
        except Exception:
            return None
        return {
            "project_id": info.plugin_id,
            "name": info.name,
            "version": info.version,
            "description": info.description,
            "digest": info.digest,
            "complete": bool(info.complete),
            "installed_version": info.installed_version,
        }

    # ------------------------------------------------------------------ 用户操作（仅界面）
    def _on_gui_thread(self) -> bool:
        try:
            from PyQt5.QtCore import QThread
            from PyQt5.QtWidgets import QApplication
        except Exception:
            return False
        app = QApplication.instance()
        if app is None:
            return False
        try:
            return QThread.currentThread() is app.thread()
        except Exception:
            return False

    def _require_gui(self) -> str:
        if not self._on_gui_thread():
            return "此操作需要图形界面线程。"
        return ""

    def _choose_export_path(self, suggested_name: str) -> str:
        error = self._require_gui()
        if error:
            raise RuntimeError(error)
        from PyQt5.QtWidgets import QFileDialog, QWidget

        parent = self.window if isinstance(self.window, QWidget) else None
        path, _selected = QFileDialog.getSaveFileName(
            parent,
            "导出插件",
            suggested_name,
            "BandScope 插件包 (*.bsplugin);;所有文件 (*)",
        )
        return str(path or "")

    def _confirm_overwrite(self, path: Path) -> bool:
        error = self._require_gui()
        if error:
            raise RuntimeError(error)
        from PyQt5.QtWidgets import QMessageBox, QWidget

        parent = self.window if isinstance(self.window, QWidget) else None
        answer = QMessageBox.question(
            parent,
            "文件已存在",
            f"目标文件已存在：{Path(path).name}\n是否覆盖？",
            QMessageBox.Yes | QMessageBox.No,
            QMessageBox.No,
        )
        return answer == QMessageBox.Yes

    def _show_text_dialog(self, title: str, text: str) -> None:
        error = self._require_gui()
        if error:
            raise RuntimeError(error)
        from PyQt5.QtWidgets import (
            QDialog,
            QDialogButtonBox,
            QPlainTextEdit,
            QVBoxLayout,
            QWidget,
        )

        parent = self.window if isinstance(self.window, QWidget) else None
        dialog = QDialog(parent)
        dialog.setWindowTitle(str(title))
        dialog.resize(900, 640)
        layout = QVBoxLayout(dialog)
        viewer = QPlainTextEdit(dialog)
        viewer.setReadOnly(True)
        viewer.setPlainText(str(text))
        layout.addWidget(viewer)
        buttons = QDialogButtonBox(QDialogButtonBox.Close, parent=dialog)
        buttons.rejected.connect(dialog.reject)
        buttons.clicked.connect(dialog.accept)
        layout.addWidget(buttons)
        dialog.exec_()

    def _open_in_file_manager(self, path: Path) -> bool:
        error = self._require_gui()
        if error:
            return False
        try:
            from PyQt5.QtCore import QUrl
            from PyQt5.QtGui import QDesktopServices
        except Exception:
            return False
        try:
            return bool(QDesktopServices.openUrl(QUrl.fromLocalFile(str(path))))
        except Exception:
            return False

    def _invoke_generic_open(self, plugin_id: str):
        for holder in (self._session, self.window):
            if holder is None:
                continue
            for name in ("open_plugin_panel", "show_plugin_panel", "focus_plugin_panel"):
                function = getattr(holder, name, None)
                if not callable(function):
                    continue
                try:
                    outcome = function(plugin_id)
                except Exception:
                    return False
                return True if outcome is None else bool(outcome)
        return None

    def _user_action_base(self, card_id, action: str, info: Optional[ProjectInfo],
                          project_id: str) -> Dict[str, Any]:
        payload: Dict[str, Any] = {
            "card_id": str(card_id or ""),
            "action": str(action),
            "project_id": str(info.plugin_id if info is not None else project_id or ""),
        }
        if info is not None:
            payload["version"] = info.version
            payload["digest"] = info.digest
        return payload

    def _user_install(self, card_id, action: str, info: ProjectInfo) -> dict:
        base = self._user_action_base(card_id, action, info, info.plugin_id)
        if self._manager is None:
            return {
                "ok": False,
                "error_code": "install_unavailable",
                **base,
                "executed": False,
                "message": "当前窗口没有插件管理器，不能安装。",
            }
        roots = self._roots(info)
        before_summary = self._trial_summary(info.plugin_id, info)
        installed_before = str(info.installed_version or "")
        is_update = bool(installed_before)
        declared_version = str(info.version or "")
        try:
            result = install_project(
                info.path,
                manager=self._manager,
                app_version=self._app_version,
                store=self._store,
            )
        except ProjectError as exc:
            code = "declined" if exc.code == "cancelled" else exc.code
            return {
                "ok": False,
                "error_code": code,
                **base,
                "executed": False,
                "message": _scrub(exc.message, roots, limit=280),
            }
        except Exception as exc:
            code = "install_failed"
            message = str(exc) if isinstance(exc, (BuildError, PluginError)) else type(exc).__name__
            return {
                "ok": False,
                "error_code": code,
                **base,
                "executed": False,
                "message": _scrub(message, roots, limit=280),
            }
        try:
            after = self._store.get(info.plugin_id)
        except ProjectError:
            after = info
        after_summary = self._trial_summary(info.plugin_id, after)
        trial_version = (
            str(after_summary.get("version") or "")
            if after_summary.get("state") == "running" else ""
        )
        kind = "update" if is_update else "install"
        label = "更新安装" if is_update else "安装"
        message = (
            f"{label}完成：v{result.version} 将在下次启动加载；"
            f"当前窗口试用版本：{trial_version or '无'}。"
        )
        if result.bumped:
            message += f" 已自动提升补丁版本：v{declared_version} → v{result.version}。"
        return {
            "ok": True,
            "action": action,
            "card_id": str(card_id or ""),
            "project_id": info.plugin_id,
            "kind": kind,
            "label": label,
            "version": result.version,
            "digest": result.digest,
            "package_sha256": result.package_sha256,
            "installed_version": result.version,
            "previous_installed_version": installed_before,
            "next_start_version": result.version,
            "declared_version": declared_version,
            "bumped": bool(result.bumped),
            "bumped_from": declared_version if result.bumped else "",
            "trial_version": trial_version,
            "trial_state": after_summary.get("state", "idle"),
            "project_version": after.version,
            "project_digest": after.digest,
            "executed": True,
            "message": message,
        }

    def _user_export(self, card_id, action: str, info: ProjectInfo) -> dict:
        base = self._user_action_base(card_id, action, info, info.plugin_id)
        roots = self._roots(info)
        suggested = f"BandScope-{info.plugin_id}-{info.version}.bsplugin"
        try:
            chosen = self._choose_export_path(suggested)
        except Exception as exc:
            return {
                "ok": False,
                "error_code": "gui_unavailable",
                **base,
                "executed": False,
                "message": _scrub(str(exc), roots, limit=200),
            }
        if not chosen:
            return {
                "ok": False,
                "error_code": "cancelled",
                **base,
                "executed": False,
                "message": "已取消导出。",
            }
        target = Path(chosen)
        if target.suffix.lower() != ".bsplugin":
            if target.suffix == "":
                target = Path(str(target) + ".bsplugin")
            else:
                return {
                    "ok": False,
                    "error_code": "invalid_destination",
                    **base,
                    "executed": False,
                    "message": "导出文件名必须以 .bsplugin 结尾。",
                }
        if target.exists():
            try:
                confirmed = self._confirm_overwrite(target)
            except Exception as exc:
                return {
                    "ok": False,
                    "error_code": "gui_unavailable",
                    **base,
                    "executed": False,
                    "message": _scrub(str(exc), roots, limit=200),
                }
            if not confirmed:
                return {
                    "ok": False,
                    "error_code": "cancelled",
                    **base,
                    "executed": False,
                    "message": "目标文件已存在，未覆盖。",
                }
        declared_version = str(info.version or "")
        try:
            result = export_project(
                info.path,
                target,
                app_version=self._app_version,
                store=self._store,
            )
        except ProjectError as exc:
            code = "declined" if exc.code == "cancelled" else exc.code
            return {
                "ok": False,
                "error_code": code,
                **base,
                "executed": False,
                "message": _scrub(exc.message, roots, limit=280),
            }
        except Exception as exc:
            message = str(exc) if isinstance(exc, (BuildError, PluginError)) else type(exc).__name__
            return {
                "ok": False,
                "error_code": "export_failed",
                **base,
                "executed": False,
                "message": _scrub(message, roots, limit=280),
            }
        try:
            after = self._store.get(info.plugin_id)
        except ProjectError:
            after = info
        message = f"已导出 v{result.version}：{result.path.name}。"
        if result.bumped:
            message += f" 已自动提升补丁版本：v{declared_version} → v{result.version}。"
        return {
            "ok": True,
            "action": action,
            "card_id": str(card_id or ""),
            "project_id": info.plugin_id,
            "version": result.version,
            "digest": result.content_digest,
            "file_name": result.path.name,
            "package_sha256": result.package_sha256,
            "declared_version": declared_version,
            "bumped": bool(result.bumped),
            "bumped_from": declared_version if result.bumped else "",
            "project_version": after.version,
            "project_digest": after.digest,
            "executed": True,
            "message": message,
        }

    def _user_source(self, card_id, action: str, info: ProjectInfo) -> dict:
        base = self._user_action_base(card_id, action, info, info.plugin_id)
        roots = self._roots(info)
        try:
            files = self._store.read_files(info.plugin_id)
        except ProjectError as exc:
            return {
                "ok": False,
                "error_code": exc.code,
                **base,
                "executed": False,
                "message": _scrub(exc.message, roots, limit=240),
            }
        parts: List[str] = []
        listed: List[str] = []
        total = 0
        for relative in sorted(files):
            data = files[relative]
            if b"\x00" in data:
                continue
            try:
                text = data.decode("utf-8")
            except UnicodeDecodeError:
                continue
            block = f"===== {relative} =====\n{text}"
            if total + len(block) > MAX_SOURCE_CHARS:
                parts.append(block[: max(0, MAX_SOURCE_CHARS - total)])
                parts.append("\n…（内容已截断）")
                listed.append(relative)
                break
            parts.append(block)
            listed.append(relative)
            total += len(block)
        body = "\n".join(parts)
        try:
            self._show_text_dialog(
                f"{info.name} {info.version} · 源码", body
            )
        except Exception as exc:
            return {
                "ok": False,
                "error_code": "viewer_unavailable",
                **base,
                "executed": False,
                "message": _scrub(f"无法打开源码查看窗口：{type(exc).__name__}", roots, limit=200),
            }
        return {
            "ok": True,
            "action": action,
            "card_id": str(card_id or ""),
            "project_id": info.plugin_id,
            "version": info.version,
            "digest": info.digest,
            "shown": True,
            "files": listed,
            "characters": len(body),
        }

    def _user_diff(self, card_id, action: str, info: ProjectInfo) -> dict:
        base = self._user_action_base(card_id, action, info, info.plugin_id)
        roots = self._roots(info)
        try:
            payload = self._diff_payload(info)
        except ProjectError as exc:
            return {
                "ok": False,
                "error_code": exc.code,
                **base,
                "executed": False,
                "message": _scrub(exc.message, roots, limit=240),
            }
        text = payload["diff"] if payload["diff"] else "没有差异。"
        try:
            self._show_text_dialog(
                f"{info.name} {info.version} · 与上次成功修订的差异", text
            )
        except Exception as exc:
            return {
                "ok": False,
                "error_code": "viewer_unavailable",
                **base,
                "executed": False,
                "message": _scrub(f"无法打开差异查看窗口：{type(exc).__name__}", roots, limit=200),
            }
        return {
            "ok": True,
            "action": action,
            "card_id": str(card_id or ""),
            "project_id": info.plugin_id,
            "version": info.version,
            "digest": info.digest,
            "shown": True,
            "identical": bool(payload["identical"]),
            "changes": payload["changes"],
            "truncated": bool(payload["truncated"]),
        }

    def _user_folder(self, card_id, action: str, info: ProjectInfo) -> dict:
        base = self._user_action_base(card_id, action, info, info.plugin_id)
        try:
            opened = bool(self._open_in_file_manager(info.path))
        except Exception:
            opened = False
        if not opened:
            return {
                "ok": False,
                "error_code": "gui_unavailable",
                **base,
                "executed": False,
                "message": "无法在系统文件管理器中打开工程目录。",
            }
        return {
            "ok": True,
            "action": action,
            "card_id": str(card_id or ""),
            "project_id": info.plugin_id,
            "version": info.version,
            "digest": info.digest,
            "opened": True,
            "executed": True,
        }

    def _plugin_card_widget(self, plugin_id: str):
        """取插件面板所在的卡片控件（PluginSession 的挂载登记或页面卡片表）。"""
        key = str(plugin_id)
        session = self._session
        for attr in ("_cards", "_analysis_cards"):
            mapping = getattr(session, attr, None) if session is not None else None
            if isinstance(mapping, Mapping):
                widget = mapping.get(key)
                if widget is not None:
                    return widget
        page_render = getattr(self.window, "page_render", None)
        if page_render is not None:
            mapping = getattr(page_render, "_extension_cards", None)
            if isinstance(mapping, Mapping):
                entry = mapping.get(key)
                if isinstance(entry, (tuple, list)) and entry:
                    return entry[0]
                if entry is not None:
                    return entry
        return None

    def _plugin_entry_points(self, plugin_id: str) -> List[Dict[str, str]]:
        """无独立面板时列出插件实际声明的分析动作 / 设置等入口。"""
        key = str(plugin_id)
        points: List[Dict[str, str]] = []
        seen = set()
        record = self._manager.record(key) if self._manager is not None else None
        instance = getattr(record, "instance", None) if record is not None else None
        manifest = getattr(record, "manifest", None) or getattr(instance, "manifest", None)
        capabilities = set(str(item) for item in (getattr(manifest, "capabilities", ()) or ()))

        def add(kind: str, action_id: str, label: str, where: str) -> None:
            token = (kind, action_id or label)
            if token in seen or not (action_id or label):
                return
            seen.add(token)
            item = {"kind": kind, "label": label or action_id, "where": where}
            if action_id:
                item["action_id"] = action_id
            points.append(item)

        integration = getattr(instance, "integration_actions", None) if instance is not None else None
        if callable(integration):
            try:
                declarations = list(integration() or ())
            except Exception:
                declarations = []
            for item in declarations:
                if isinstance(item, Mapping):
                    local = str(item.get("action_id") or item.get("id") or "")
                    label = str(item.get("label") or local)
                else:
                    local = str(getattr(item, "action_id", "") or "")
                    label = str(getattr(item, "label", "") or local)
                if local:
                    add("integration_action", f"{key}:{local}", label,
                        "视图右键「处理分析」菜单")
        numeric = getattr(instance, "numeric_actions", None) if instance is not None else None
        if callable(numeric):
            try:
                declarations = list(numeric() or ())
            except Exception:
                declarations = []
            for item in declarations:
                if isinstance(item, Mapping):
                    local = str(item.get("action_id") or "")
                    label = str(item.get("title") or local)
                else:
                    local = str(getattr(item, "action_id", "") or "")
                    label = str(getattr(item, "title", "") or local)
                if local:
                    add("numeric_action", f"plugin:{key}:{local}", label,
                        "已加载插件公开动作（Agent / MCP / 宿主调用）")
        if instance is None:
            prefix = f"plugin:{key}:"
            for full in self.plugin_actions():
                if str(full).startswith(prefix):
                    local = str(full)[len(prefix):]
                    add("numeric_action", str(full), local,
                        "已加载插件公开动作（Agent / MCP / 宿主调用）")
        if capabilities & {"data_snapshot_2d", "analysis_task", "result_curve_1d"}:
            add("analysis_task", "", "二维结果页分析任务", "二维结果页上的插件分析入口")
        if (capabilities & {"integration_action", "derived_result"}) and not any(
            item.get("kind") == "integration_action" for item in points
        ):
            add("derived_result", "", "派生结果与集成动作", "视图右键「处理分析」菜单")
        if "plugin_settings" in capabilities:
            add("plugin_settings", "", "插件设置", "插件管理「已安装」条目末尾的「设置」")
        return points

    def _reveal_plugin_panel(self, plugin_id: str, card) -> bool:
        """把已挂载的插件面板卡片显示、置顶、聚焦并滚动到可见位置。"""
        try:
            from PyQt5.QtCore import QPoint, Qt
            from PyQt5.QtWidgets import QWidget
        except Exception:
            return False
        if card is None or not isinstance(card, QWidget):
            return False
        page = getattr(self.window, "page_render", None)
        if page is None and self._session is not None:
            page = getattr(self._session, "_page_render", None)
        try:
            right_panel = getattr(self.window, "right_panel", None)
            if right_panel is not None and callable(getattr(right_panel, "isHidden", None)):
                if right_panel.isHidden():
                    right_panel.show()
            stack = getattr(self.window, "page_container", None)
            if (page is not None and stack is not None
                    and callable(getattr(stack, "indexOf", None))
                    and callable(getattr(stack, "setCurrentWidget", None))):
                if stack.indexOf(page) >= 0:
                    stack.setCurrentWidget(page)
        except Exception:
            pass
        try:
            if page is not None:
                setter = getattr(page, "set_extension_card_visible", None)
                if callable(setter):
                    try:
                        setter(plugin_id, True, animate=False)
                    except TypeError:
                        setter(plugin_id, True)
                relayout = getattr(page, "relayout_scroll_content", None)
                if callable(relayout):
                    try:
                        relayout()
                    except Exception:
                        pass
        except Exception:
            pass
        try:
            card.setVisible(True)
            card.show()
            card.raise_()
            if page is not None:
                relayout = getattr(page, "relayout_scroll_content", None)
                if callable(relayout):
                    try:
                        relayout()
                    except Exception:
                        pass
        except Exception:
            pass
        try:
            scroll = getattr(page, "scroll", None) if page is not None else None
            content = getattr(page, "container", None) if page is not None else None
            if scroll is not None and content is not None:
                position = card.mapTo(content, QPoint(0, 0))
                viewport_h = max(1, int(scroll.height()))
                content_h = max(1, int(content.height()))
                x = max(0, (int(scroll.width()) - int(content.width())) // 2)
                min_y = min(0, viewport_h - content_h)
                target_y = max(min_y, min(0, -int(position.y()) + 12))
                animation = getattr(scroll, "widget_scroll_animation", None)
                if animation is not None:
                    try:
                        animation.stop()
                    except Exception:
                        pass
                content.move(x, target_y)
                if animation is not None:
                    try:
                        animation.setCurrent([x, target_y])
                        animation.setTarget([x, target_y])
                    except Exception:
                        pass
                try:
                    scroll.update()
                except Exception:
                    pass
        except Exception:
            pass
        focus_target = card
        try:
            for child in card.findChildren(QWidget):
                if not child.isHidden() and child.focusPolicy() != Qt.NoFocus:
                    focus_target = child
                    break
        except Exception:
            pass
        try:
            focus_target.setFocus(Qt.OtherFocusReason)
        except TypeError:
            try:
                focus_target.setFocus()
            except Exception:
                pass
        except Exception:
            pass
        try:
            if callable(getattr(self.window, "raise_", None)):
                self.window.raise_()
            if callable(getattr(self.window, "activateWindow", None)):
                self.window.activateWindow()
        except Exception:
            pass
        return True

    def _user_open(self, card_id, action: str, info: ProjectInfo) -> dict:
        base = self._user_action_base(card_id, action, info, info.plugin_id)
        summary = self._trial_summary(info.plugin_id, info)
        if summary.get("state") != "running":
            return {
                "ok": False,
                "error_code": "not_loaded",
                **base,
                "executed": False,
                "message": "该工程当前没有运行的试用实例，无法打开插件面板。",
            }
        outcome = self._invoke_generic_open(info.plugin_id)
        if outcome is True:
            return {
                "ok": True,
                "action": action,
                "card_id": str(card_id or ""),
                "project_id": info.plugin_id,
                "version": info.version,
                "digest": info.digest,
                "opened": True,
                "active_version": summary.get("version", ""),
                "executed": True,
                "message": "已打开插件面板。",
            }
        if outcome is False:
            return {
                "ok": False,
                "error_code": "open_failed",
                **base,
                "executed": False,
                "message": "插件面板未能打开。",
            }
        card = self._plugin_card_widget(info.plugin_id)
        if card is not None:
            if self._reveal_plugin_panel(info.plugin_id, card):
                return {
                    "ok": True,
                    "action": action,
                    "card_id": str(card_id or ""),
                    "project_id": info.plugin_id,
                    "version": info.version,
                    "digest": info.digest,
                    "opened": True,
                    "active_version": summary.get("version", ""),
                    "executed": True,
                    "message": "已打开插件面板。",
                }
            return {
                "ok": False,
                "error_code": "open_failed",
                **base,
                "executed": False,
                "message": "插件面板未能打开。",
            }
        entry_points = self._plugin_entry_points(info.plugin_id)
        if entry_points:
            labels = [str(item.get("label") or item.get("action_id") or "")
                      for item in entry_points]
            message = ("该插件没有可独立打开的面板；可用入口：" +
                       "；".join(label for label in labels if label))
            return {
                "ok": False,
                **base,
                "opened": False,
                "entry_points": entry_points,
                "executed": False,
                "message": message,
            }
        return {
            "ok": False,
            "error_code": "no_panel",
            **base,
            "opened": False,
            "entry_points": [],
            "executed": False,
            "message": "该插件没有可打开的面板，也没有可用的分析或动作入口。",
        }

    def _user_trial_action(self, card_id, action: str, info: ProjectInfo) -> dict:
        base = self._user_action_base(card_id, action, info, info.plugin_id)
        roots = self._roots(info)
        trial = self._trial_manager()
        if trial is None:
            return {
                "ok": False,
                "error_code": "trial_unavailable",
                **base,
                "executed": False,
                "message": "当前窗口没有可用的插件会话，不能操作试用。",
            }
        canonical = _ACTION_ALIASES.get(action, action)
        status = self._trial_status(info.plugin_id)
        trial_state = str(status.state) if status is not None else "idle"
        if canonical in ("reload", "restore") and trial_state == "idle":
            return {
                "ok": False,
                "error_code": "not_loaded",
                **base,
                "executed": False,
                "message": "该工程当前没有试用记录。",
            }
        try:
            if canonical == "reload":
                result = trial.reload(info.plugin_id, confirm=lambda revision: True)
            elif canonical == "restore":
                result = trial.restore_previous(info.plugin_id)
            else:
                result = trial.end(info.plugin_id)
        except Exception as exc:
            return {
                "ok": False,
                "error_code": "trial_failed",
                **base,
                "executed": False,
                "message": _scrub(f"试用操作失败：{type(exc).__name__}", roots, limit=200),
            }
        if canonical == "end_trial":
            receipt = self._trial_result_receipt(
                result,
                info=info,
                version=info.version,
                digest=info.digest,
                action=action,
                card_id=str(card_id or ""),
                failure_code="end_failed",
            )
            try:
                source_preserved = bool(self._store.get(info.plugin_id))
            except ProjectError:
                source_preserved = (self._store.root / info.plugin_id).is_dir()
            receipt["source_preserved"] = source_preserved
            if receipt.get("ok"):
                receipt["executed"] = True
            return receipt
        receipt = self._trial_result_receipt(
            result,
            info=info,
            version=info.version,
            digest=info.digest,
            action=action,
            card_id=str(card_id or ""),
            failure_code="reload_failed" if canonical == "reload" else "restore_failed",
        )
        return receipt

    def user_action(self, card_id, action, *, project_id) -> dict:
        action_text = str(action or "").strip()
        project_text = str(project_id or "")
        card_text = str(card_id or "")
        canonical_action = _ACTION_ALIASES.get(action_text, action_text)
        if canonical_action not in USER_ACTIONS:
            return {
                "ok": False,
                "error_code": "unknown_action",
                "card_id": card_text,
                "action": action_text,
                "project_id": project_text,
                "version": "",
                "digest": "",
                "executed": False,
                "message": f"未知的插件卡片操作：{action_text}",
            }
        try:
            info = self._store.get(project_text)
        except ProjectError as exc:
            code = exc.code if exc.code in ("not_found", "invalid") else exc.code
            return {
                "ok": False,
                "error_code": code,
                "card_id": card_text,
                "action": action_text,
                "project_id": project_text,
                "version": "",
                "digest": "",
                "executed": False,
                "message": _scrub(exc.message, self._roots(), limit=240),
            }
        if canonical_action == "install":
            return self._user_install(card_text, action_text, info)
        if canonical_action == "export":
            return self._user_export(card_text, action_text, info)
        if canonical_action == "source":
            return self._user_source(card_text, action_text, info)
        if canonical_action == "diff":
            return self._user_diff(card_text, action_text, info)
        if canonical_action == "folder":
            return self._user_folder(card_text, action_text, info)
        if canonical_action == "open":
            return self._user_open(card_text, action_text, info)
        return self._user_trial_action(card_text, action_text, info)

    def open_directory(self) -> None:
        try:
            root = Path(self._store.root)
            root.mkdir(parents=True, exist_ok=True)
        except OSError:
            return None
        try:
            self._open_in_file_manager(root)
        except Exception:
            pass
        return None

    # ------------------------------------------------------------------ 已加载插件动作
    def plugin_actions(self) -> List[str]:
        session = self._session
        lister = getattr(session, "list_actions", None) if session is not None else None
        if not callable(lister):
            return []
        try:
            raw = lister()
        except Exception:
            return []
        ids: List[str] = []
        for item in raw or ():
            if isinstance(item, Mapping):
                value = item.get("action_id")
            else:
                value = getattr(item, "action_id", None)
            if isinstance(value, str) and value.strip():
                ids.append(value.strip())
        return sorted(set(ids))

    def _tool_list_plugin_actions(self, args) -> dict:
        session = self._session
        lister = getattr(session, "list_actions", None) if session is not None else None
        if not callable(lister):
            return failure(
                "plugin_host_unavailable",
                executed=False,
                actions=[],
                count=0,
                message="当前窗口没有已加载插件动作接口。",
            )
        try:
            raw = lister()
        except Exception as exc:
            return failure(
                "plugin_host_error",
                executed=False,
                actions=[],
                count=0,
                message=_scrub(str(exc), self._roots(), limit=200),
            )
        actions: List[Dict[str, Any]] = []
        for item in raw or ():
            if isinstance(item, Mapping):
                actions.append(_sanitize_json(dict(item), self._roots()))
            elif callable(getattr(item, "to_mapping", None)):
                actions.append(_sanitize_json(item.to_mapping(), self._roots()))
        actions.sort(key=lambda entry: str(entry.get("action_id") or ""))
        return {"ok": True, "actions": actions, "count": len(actions)}

    def _tool_describe_plugin_action(self, args) -> dict:
        if not isinstance(args, dict):
            return _bounds_error("arguments 必须是对象。")
        action_id = args.get("action_id")
        if not isinstance(action_id, str) or not action_id.strip():
            return _bounds_error("action_id 必须是非空字符串。", field="action_id", expected="plugin:<plugin_id>:<action_id>")
        session = self._session
        describer = getattr(session, "describe_action", None) if session is not None else None
        if not callable(describer):
            return failure(
                "plugin_host_unavailable",
                action_id=action_id,
                executed=False,
                message="当前窗口没有已加载插件动作接口。",
            )
        try:
            raw = describer(action_id)
        except Exception as exc:
            return failure(
                "plugin_host_error",
                action_id=action_id,
                executed=False,
                message=_scrub(str(exc), self._roots(), limit=200),
            )
        if not isinstance(raw, Mapping):
            return failure("plugin_host_error", action_id=action_id, executed=False,
                           message="动作接口返回了无法识别的结果。")
        if raw.get("ok") is True:
            action = _sanitize_json(raw.get("action"), self._roots())
            return {"ok": True, "action": action, "action_id": action_id}
        code = str(raw.get("code") or "unknown_action")
        receipt = failure(
            code,
            action_id=str(raw.get("action_id") or action_id),
            executed=False,
            message=_scrub(raw.get("message") or code, self._roots(), limit=240),
        )
        details = raw.get("details")
        if isinstance(details, Mapping) and details:
            receipt["details"] = _sanitize_json(dict(details), self._roots())
        return receipt

    def run_plugin_action(self, args) -> dict:
        if not isinstance(args, dict):
            return _bounds_error("arguments 必须是对象。")
        action_id = args.get("action_id")
        if not isinstance(action_id, str) or not action_id.strip():
            return _bounds_error("action_id 必须是非空字符串。", field="action_id", expected="plugin:<plugin_id>:<action_id>")
        request_id = args.get("request_id", "")
        source_id = args.get("source_id", "")
        page_id = args.get("page_id", "")
        params = args.get("params", {})
        if not isinstance(request_id, str):
            return _bounds_error("request_id 必须是字符串。", field="request_id", expected="string")
        if not isinstance(source_id, str) or not isinstance(page_id, str):
            return _bounds_error("source_id/page_id 必须是字符串。", field="source_id", expected="string")
        if params is None:
            params = {}
        if not isinstance(params, dict):
            return _bounds_error("params 必须是对象。", field="params", expected="object")
        session = self._session
        runner = getattr(session, "run_action", None) if session is not None else None
        if not callable(runner):
            return failure(
                "plugin_host_unavailable",
                action_id=action_id,
                request_id=request_id,
                executed=False,
                message="当前窗口没有已加载插件动作接口。",
            )
        trial = False
        try:
            plugin_id, _local = parse_action_id(action_id)
            trial = self._trial_summary(plugin_id).get("state") == "running"
        except PluginError:
            plugin_id = ""
        try:
            raw = runner(
                action_id,
                source_id,
                page_id,
                dict(params),
                trial=bool(trial),
                request_id=request_id,
            )
        except Exception as exc:
            return failure(
                "plugin_host_error",
                action_id=action_id,
                request_id=request_id,
                executed=False,
                message=_scrub(str(exc), self._roots(), limit=240),
            )
        if not isinstance(raw, Mapping):
            return failure(
                "plugin_host_error",
                action_id=action_id,
                request_id=request_id,
                executed=False,
                message="动作接口返回了无法识别的结果。",
            )
        payload = _sanitize_json(dict(raw), self._roots())
        if not payload.get("ok") and isinstance(payload.get("code"), str) and "error_code" not in payload:
            payload["error_code"] = payload["code"]
        return payload

    # ------------------------------------------------------------------ 生命周期
    def shutdown(self) -> None:
        self._closed = True
        trial = self._trial
        if trial is not None:
            try:
                trial.shutdown()
            except Exception:
                pass
        self._requests.clear()
