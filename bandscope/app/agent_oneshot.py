"""One-off numeric computation for phase 7: restricted process, declared inputs and outputs.

An authorised page, curve group, 1D curve or bounded volume range is read by the host,
never by the submitted code. The code is one Python module body exposing

    compute(inputs, params) -> dict

whose keys are exactly the declared output names and whose values are finite real arrays.
Before any authorised measured value reaches the code, the host runs the same code on
small synthetic arrays derived only from the input shapes; only a run that keeps the
contract proceeds to the authorised read-only input. The result file comes back through
worker_output, then the host checks dimensionality, axis lengths, monotonic coordinates,
units, finite values and size limits before building a JSON-safe receipt.

The only execution environment is the verified restricted process of bandscope.agent.sandbox
(the same launcher and verdict rules as agent_worker). When isolation is unavailable or its
verdict does not match this environment the call returns isolation_unavailable with the
reason and the alternative paths; it never falls back to an ordinary Python process.
"""
from __future__ import annotations

import ast
from contextlib import contextmanager
from dataclasses import dataclass, field
import hashlib
import json
import math
import os
import re
import shutil
import tempfile
import time
from pathlib import Path

import numpy as np

from bandscope.agent import sandbox
from bandscope.agent.tools import Rejected
from bandscope.agent.worker_output import FieldSpec, ResultSpec, read_result
from bandscope.app import volume_results
from bandscope.app.agent_worker import isolation_passed, verdict_path

# ---------------------------------------------------------------------------
# Limits and vocabulary
# ---------------------------------------------------------------------------
DEFAULT_TIMEOUT = 30.0
MAX_CODE_CHARS = 65536
MAX_INPUTS = 8
MAX_OUTPUTS = 8
MAX_INPUT_BYTES = 32 * 1024 ** 2
MAX_OUTPUT_BYTES = 32 * 1024 ** 2
MAX_CURVES = 64
MAX_PARAMS_BYTES = 65536
WORK_PREFIX = "bandscope-oneshot-"

KINDS = ("curve", "curves", "map2d", "volume3d", "volume4d")
VOLUME_KINDS = {"volume3d": ("X", "Y", "E"), "volume4d": ("X", "Y", "E", "T")}
AXES_COUNT = {"curve": 1, "curves": 1, "map2d": 2, "volume3d": 3, "volume4d": 4}
ROLES = ("X", "Y", "E", "T")
ALLOWED_IMPORTS = ("numpy",)

NAME_PATTERN = re.compile(r"[a-z][a-z0-9_]{0,31}")
FILENAME_PATTERN = re.compile(r"[\w-][\w -]{0,95}\.npz")

#: Units that do not claim a physical calibration of the bound axes.
ARBITRARY_UNITS = frozenset({
    "", "a.u.", "a.u", "au", "a.u. (arb.)", "arb. units", "arb.u.", "arb. u.",
    "arbitrary units", "counts", "count", "1",
})

#: Output declaration fields and input fields fixed by the plan contract (§8.2).
OUTPUT_KEYS = frozenset({"name", "kind", "unit", "axes", "filename"})
INPUT_KEYS = frozenset({"name", "kind", "source_id", "page_id", "result_id", "revision",
                        "ranges", "frames", "reference"})
ARG_KEYS = frozenset({"request_id", "inputs", "code", "params", "outputs"})

#: Calls and attributes the submitted module may not contain (static first layer;
#: the child's audit hook and the AppContainer are the enforcing layers).
FORBIDDEN_CALLS = frozenset({
    "open", "eval", "exec", "compile", "__import__", "input", "breakpoint", "help",
    "exit", "quit", "globals", "locals", "vars", "dir", "getattr", "setattr", "delattr",
})
FORBIDDEN_ATTRS = frozenset({
    "__subclasses__", "__bases__", "__base__", "__mro__", "__globals__", "__builtins__",
    "__loader__", "__code__", "__closure__", "__reduce__", "__reduce_ex__",
    "__getattribute__", "__setattr__", "__delattr__", "__dict__", "__class__",
    "__import__", "gi_frame", "cr_frame", "f_globals", "f_locals", "tb_frame",
})
FORBIDDEN_NAMES = frozenset({
    "__builtins__", "__import__", "__loader__", "__spec__", "__package__",
})

#: Audit events the submitted code must never trigger.
BLOCKED_AUDIT_EVENTS = frozenset({
    "os.system", "os.exec", "os.spawn", "os.fork", "os.posix_spawn", "os.startfile",
    "os.mkdir", "os.remove", "os.rename", "os.rmdir", "os.chmod", "os.chown",
    "os.truncate", "os.utime", "os.link", "os.symlink", "os.listdir", "os.scandir",
    "os.putenv", "subprocess.Popen", "socket.__new__", "socket.connect", "socket.bind",
    "socket.getaddrinfo", "socket.gethostbyname", "ctypes.dlopen", "ctypes.dlsym",
    "glob.glob", "shutil.copyfile", "shutil.copymode", "shutil.copytree", "shutil.move",
    "shutil.rmtree", "webbrowser.open", "urllib.Request", "http.client.connect",
    "ftplib.connect", "smtplib.connect",
})

ISOLATION_ALTERNATIVES = (
    {"id": "switch_to_plugin_authoring", "label": "切到插件制作，把方法做成可复用插件"},
    {"id": "use_existing_tools", "label": "改用已有分析工具或已加载插件动作"},
    {"id": "ask_user_fill_in", "label": "自己填写做法或缩小范围"},
)


class _Cancelled(Exception):
    def __init__(self, phase):
        super().__init__("cancelled")
        self.phase = phase


# ---------------------------------------------------------------------------
# Restricted child program (written to the work directory by the host)
# ---------------------------------------------------------------------------
CHILD = r'''
import json
import os
import sys

import numpy as np


class Contract(BaseException):
    def __init__(self, reason, **details):
        BaseException.__init__(self, reason)
        self.reason = reason
        self.details = details


work = sys.argv[1]
with open(os.path.join(work, "request.json"), encoding="utf-8") as handle:
    request = json.load(handle)
with np.load(os.path.join(work, "input.npz"), allow_pickle=False) as archive:
    stored = {name: np.array(archive[name], copy=True) for name in archive.files}
with open(os.path.join(work, "code.py"), encoding="utf-8") as handle:
    source = handle.read()


def make_axes(metas, prefix):
    axes = []
    for position, meta in enumerate(metas):
        entry = dict(meta)
        entry["values"] = stored[prefix + "_a%d" % position]
        entry["values"].setflags(write=False)
        entry["indices"] = stored[prefix + "_i%d" % position]
        entry["indices"].setflags(write=False)
        axes.append(entry)
    return axes


inputs = {}
for spec in request["inputs"]:
    number = spec["index"]
    data = stored["%d_data" % number]
    data.setflags(write=False)
    item = {
        "kind": spec["kind"],
        "data": data,
        "axes": make_axes(spec.get("axes") or [], "%d" % number),
    }
    if spec.get("labels") is not None:
        item["labels"] = list(spec["labels"])
    if spec.get("has_reference"):
        reference = stored["%d_ref" % number]
        reference.setflags(write=False)
        item["reference"] = {
            "data": reference,
            "axes": make_axes(spec.get("reference_axes") or [], "%d_ref" % number),
            "indices": stored["%d_ref_indices" % number],
        }
        item["reference"]["indices"].setflags(write=False)
    inputs[spec["name"]] = item
params = request["params"]
outputs = request["outputs"]
max_bytes = int(request["max_bytes"])

io_allowed = [False]
violation = [None]


def audit(event, args):
    if event == "open":
        if not io_allowed[0]:
            violation[0] = ("io_attempt", {"operation": "open"})
            raise Contract("io_attempt", operation="open")
        return
    if event == "import":
        name = str(args[0] or "")
        root = name.split(".")[0]
        if root not in ("numpy",):
            violation[0] = ("disallowed_import", {"module": name[:64]})
            raise Contract("disallowed_import", module=name[:64])
        return
    if event in request.get("blocked_events", ()):
        violation[0] = ("disallowed_operation", {"operation": str(event)[:64]})
        raise Contract("disallowed_operation", operation=str(event)[:64])


ALLOWED_EVENTS = set("""__EVENTS__""".split())
sys.addaudithook(audit)


def safe_message(error):
    text = str(error)
    try:
        text = text.replace(work, "<work>")
    except Exception:
        pass
    text = "".join(ch for ch in text if ch.isprintable())
    return text[:300]


def write_json(name, payload):
    io_allowed[0] = True
    try:
        with open(os.path.join(work, name), "w", encoding="utf-8") as handle:
            json.dump(payload, handle, ensure_ascii=False)
    finally:
        io_allowed[0] = False


try:
    namespace = {"__name__": "bandscope_oneshot_user", "__builtins__": __builtins__}
    code = compile(source, "<oneshot>", "exec")
    exec(code, namespace)
    function = namespace.get("compute")
    if not callable(function):
        raise Contract("missing_entry")
    returned = function(inputs, params)
    if violation[0] is not None:
        raise Contract(violation[0][0], **violation[0][1])
    if not isinstance(returned, dict):
        raise Contract("return_type")
    declared = {item["name"]: item for item in outputs}
    for name in declared:
        if name not in returned:
            raise Contract("missing_output", output=name)
    for key in returned:
        if key not in declared:
            raise Contract("unexpected_output", output=str(key)[:64])
    fields = {}
    total = 0
    for item in outputs:
        name = item["name"]
        value = returned[name]
        if isinstance(value, (str, bytes, bytearray, dict)):
            raise Contract("bad_dtype", output=name)
        try:
            array = np.asarray(value)
        except Exception:
            raise Contract("bad_dtype", output=name)
        if array.dtype.kind not in ("i", "u", "f"):
            raise Contract("bad_dtype", output=name)
        try:
            array = np.asarray(array, dtype=np.float64)
        except Exception:
            raise Contract("bad_dtype", output=name)
        expected = list(item["shape"])
        if array.ndim != len(expected):
            raise Contract("shape_mismatch", output=name, expected_shape=expected,
                           actual_shape=list(array.shape))
        for want, got in zip(expected, array.shape):
            if want is not None and int(want) != int(got):
                raise Contract("shape_mismatch", output=name, expected_shape=expected,
                               actual_shape=list(array.shape))
        if item["kind"] == "curves" and not (1 <= int(array.shape[0]) <= int(item["max_curves"])):
            raise Contract("shape_mismatch", output=name, expected_shape=expected,
                           actual_shape=list(array.shape))
        if not np.isfinite(array).all():
            raise Contract("nonfinite", output=name)
        fields[item["field"]] = array
        total += int(array.nbytes)
    if total > max_bytes - 65536:
        raise Contract("output_too_large", bytes=int(total), limit=int(max_bytes))
    units = {item["field"]: item["unit"] for item in outputs if item.get("unit")}
    meta = np.array(json.dumps({"units": units}, ensure_ascii=False))
    io_allowed[0] = True
    try:
        np.savez(os.path.join(work, "result.npz"), __meta__=meta, **fields)
    finally:
        io_allowed[0] = False
except Contract as error:
    details = {}
    for key, value in error.details.items():
        if isinstance(value, bool) or value is None or isinstance(value, (int, float)):
            details[str(key)[:32]] = value
        elif isinstance(value, str):
            details[str(key)[:32]] = value[:200]
        elif isinstance(value, (list, tuple)):
            details[str(key)[:32]] = [
                item if isinstance(item, (int, float)) else str(item)[:64]
                for item in list(value)[:16]
            ]
    write_json("contract.json", {"reason": str(error.reason)[:64], **details})
    sys.exit(32)
except BaseException as error:
    kind = type(error).__name__
    memory = isinstance(error, MemoryError) or kind.endswith("MemoryError")
    message = safe_message(error)
    if not memory and ("Unable to allocate" in message or "out of memory" in message.lower()):
        memory = True
    write_json("error.json", {"type": kind[:64], "message": message, "memory": bool(memory)})
    sys.exit(1)
sys.exit(0)
'''.replace("__EVENTS__", " ".join(sorted(BLOCKED_AUDIT_EVENTS)))


# ---------------------------------------------------------------------------
# Isolation gate and private restricted runner
# ---------------------------------------------------------------------------
def _isolation_failure(request_id, reason, detail):
    return _failure(
        "isolation_unavailable", request_id=request_id, executed=False,
        reason=str(reason or "verification_missing"), detail=str(detail or ""),
        alternatives=[dict(item) for item in ISOLATION_ALTERNATIVES],
        next_action="当前环境的受限数值运行不可用或未通过验证，不会改用普通 Python 进程；"
                    "可以切到插件制作、改用已有工具，或自己填写做法。")


def isolation_status() -> dict:
    """Whether the verified restricted numeric environment is usable here, and why."""
    if not sandbox.available():
        return {"ok": False, "reason": "platform_not_supported",
                "detail": "the restricted process launcher needs Windows"}
    if isolation_passed():
        return {"ok": True, "reason": "verified"}
    path = verdict_path()
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {"ok": False, "reason": "verification_missing",
                "detail": "no isolation verification verdict for this environment"}
    if not isinstance(data, dict):
        return {"ok": False, "reason": "verification_mismatch",
                "detail": "the isolation verdict is not readable JSON"}
    return {"ok": False, "reason": "verification_mismatch",
            "detail": "the isolation verdict does not match this platform, Python or app version"}


class _RestrictedRunner:
    """One staged AppContainer + Job Object session; mirrors IsolatedRunner's launcher."""

    def __init__(self, root, timeout=DEFAULT_TIMEOUT):
        self.root = Path(root)
        self.timeout = float(timeout)
        self._base = None
        self._sandbox = None
        self._abort = False
        self._seconds = float(timeout)

    def _ensure(self):
        if self._sandbox is not None:
            return
        if not sandbox.available():
            raise Rejected("isolation_unavailable", reason="platform_not_supported")
        self.root.mkdir(parents=True, exist_ok=True)
        self._base = Path(tempfile.mkdtemp(prefix="session-", dir=self.root))
        runtime = sandbox.stage_runtime(self._base / "runtime")
        self._sandbox = sandbox.Sandbox(runtime)
        sandbox.grant(self._sandbox.sid, self._base / "runtime", "(OI)(CI)(RX)")

    @contextmanager
    def workdir(self):
        self._ensure()
        work = Path(tempfile.mkdtemp(prefix="work-", dir=self._base))
        try:
            sandbox.lower_integrity(work)
            sandbox.grant(self._sandbox.sid, work, "(OI)(CI)(M)")
            yield work
        finally:
            _remove_tree(work)

    def start(self, work, seconds):
        self._abort = False
        self._seconds = float(seconds)
        _pid, handle = self._sandbox.start(CHILD, [str(work)], str(work))
        return handle

    def wait(self, handle, cancelled=None):
        deadline = time.monotonic() + max(0.001, self._seconds)
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return self._sandbox.wait(handle, 0)
            step_ms = max(1, min(50, int(remaining * 1000)))
            result = self._sandbox.wait(handle, step_ms, terminate_on_deadline=False)
            if result.get("state") != "running":
                return result
            if self._abort or _is_cancelled(cancelled):
                self.abort()
                return self._sandbox.wait(handle, 5000)

    def abort(self):
        self._abort = True
        if self._sandbox is not None:
            try:
                self._sandbox.terminate()
            except OSError:
                pass

    def stopped(self):
        return bool(self._abort)

    def close(self):
        if self._sandbox is not None:
            try:
                self._sandbox.close()
            except Exception:
                pass
            self._sandbox = None
        if self._base is not None:
            _remove_tree(self._base)
            self._base = None


def _make_runner(root, timeout):
    return _RestrictedRunner(root, timeout)


def _remove_tree(path):
    target = Path(path)
    for _ in range(40):
        try:
            shutil.rmtree(str(target))
            return
        except FileNotFoundError:
            return
        except OSError:
            time.sleep(0.05)


def _is_cancelled(cancelled):
    if cancelled is None:
        return False
    try:
        flag = getattr(cancelled, "cancelled", None)
        if flag is not None:
            return bool(flag() if callable(flag) else flag)
        is_set = getattr(cancelled, "is_set", None)
        if callable(is_set):
            return bool(is_set())
        return bool(cancelled())
    except Exception:
        return True


def _report_progress(progress, fraction, message) -> None:
    if progress is None:
        return
    try:
        progress(float(fraction), str(message))
    except Exception:
        pass


# ---------------------------------------------------------------------------
# Small JSON-safe helpers
# ---------------------------------------------------------------------------
def _failure(code, *, request_id="", executed=False, **details):
    receipt = {"ok": False, "error_code": str(code), "executed": bool(executed)}
    if request_id:
        receipt["request_id"] = str(request_id)
    for key, value in details.items():
        receipt[key] = value
    return receipt


def _clamp_text(value, limit=300):
    text = str(value)
    text = "".join(ch for ch in text if ch.isprintable())
    return text[:limit]


def _sha256_text(text):
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _digest_value(payload):
    return hashlib.sha256(json.dumps(payload, ensure_ascii=False, sort_keys=True,
                                     default=_json_default).encode("utf-8")).hexdigest()[:24]


def _json_default(value):
    if isinstance(value, np.ndarray):
        return {"shape": [int(size) for size in value.shape], "dtype": value.dtype.name}
    if isinstance(value, (np.integer,)):
        return int(value)
    if isinstance(value, (np.floating,)):
        return float(value)
    if isinstance(value, (np.bool_,)):
        return bool(value)
    return str(value)


def _meta_value(value, depth=0):
    """A compact, hashable view of page parameters (long numeric payloads only by length)."""
    if depth > 4:
        return _clamp_text(value, 80)
    if value is None or isinstance(value, (bool, int, str)):
        if isinstance(value, str) and len(value) > 200:
            return {"text_length": len(value)}
        return value
    if isinstance(value, float):
        return value if math.isfinite(value) else str(value)
    if isinstance(value, np.ndarray):
        if value.size <= 32 and value.dtype.kind in "iuf":
            return {"array": value.reshape(-1).tolist(), "shape": list(value.shape)}
        return {"array_shape": [int(size) for size in value.shape], "dtype": value.dtype.name}
    if isinstance(value, dict):
        return {str(key)[:64]: _meta_value(item, depth + 1)
                for key, item in sorted(value.items(), key=lambda pair: str(pair[0]))[:64]
                if str(key) not in ("control_state", "camera")}
    if isinstance(value, (list, tuple)):
        if len(value) > 64 or (value and all(isinstance(item, (int, float)) for item in value[:8])):
            return {"list_length": len(value)}
        return [_meta_value(item, depth + 1) for item in value[:64]]
    return _clamp_text(value, 80)


def _direction(values):
    array = np.asarray(values, dtype=np.float64).ravel()
    if array.size <= 1:
        return "single"
    steps = np.diff(array)
    if np.all(steps > 0):
        return "increasing"
    if np.all(steps < 0):
        return "decreasing"
    return "unordered"


def _axis_summary(axis):
    return {
        "role": axis["role"], "label": axis["label"], "unit": axis["unit"],
        "size": int(axis["size"]), "direction": axis["direction"],
        "index_range": [int(axis["index_range"][0]), int(axis["index_range"][1])],
    }


# ---------------------------------------------------------------------------
# Argument and code validation
# ---------------------------------------------------------------------------
def _parse_int(value):
    return isinstance(value, (int, np.integer)) and not isinstance(value, bool)


def _validate_code(code):
    if not isinstance(code, str) or not 1 <= len(code) <= MAX_CODE_CHARS:
        raise Rejected("invalid_code", reason="length", min_chars=1, max_chars=MAX_CODE_CHARS,
                       next_action="提交 1–65536 字符的 Python 模块源码。")
    if "\x00" in code:
        raise Rejected("invalid_code", reason="length", detail="null byte")
    try:
        tree = ast.parse(code, mode="exec")
    except SyntaxError as error:
        raise Rejected("invalid_code", reason="syntax_error", line=int(error.lineno or 0),
                       column=int(error.offset or 0), message=_clamp_text(error.msg, 120),
                       next_action="修正语法错误后重新提交。") from None
    entry = None
    for node in tree.body:
        if isinstance(node, ast.AsyncFunctionDef) and node.name == "compute":
            raise Rejected("invalid_code", reason="bad_signature",
                           expected="def compute(inputs, params):")
        if isinstance(node, ast.FunctionDef) and node.name == "compute" and entry is None:
            entry = node
    if entry is None:
        raise Rejected("invalid_code", reason="missing_entry", expected="def compute(inputs, params):",
                       next_action="代码需定义顶层函数 compute(inputs, params) 并返回已声明的输出字典。")
    positional = len(entry.args.posonlyargs) + len(entry.args.args)
    if positional < 2 and entry.args.vararg is None:
        raise Rejected("invalid_code", reason="bad_signature", expected="def compute(inputs, params):")
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                root = alias.name.split(".")[0]
                if root not in ALLOWED_IMPORTS:
                    raise Rejected("invalid_code", reason="disallowed_import",
                                   module=_clamp_text(alias.name, 64), line=int(node.lineno),
                                   allowed=list(ALLOWED_IMPORTS),
                                   next_action="一次性代码只允许导入 numpy。")
        elif isinstance(node, ast.ImportFrom):
            root = str(node.module or "").split(".")[0] if not node.level else ""
            if root not in ALLOWED_IMPORTS:
                raise Rejected("invalid_code", reason="disallowed_import",
                               module=_clamp_text(node.module or ".", 64), line=int(node.lineno),
                               allowed=list(ALLOWED_IMPORTS),
                               next_action="一次性代码只允许导入 numpy。")
        elif isinstance(node, ast.Name):
            if node.id in FORBIDDEN_NAMES:
                raise Rejected("invalid_code", reason="forbidden_name", name=node.id,
                               line=int(node.lineno))
        elif isinstance(node, ast.Call):
            target = node.func
            if isinstance(target, ast.Name) and target.id in FORBIDDEN_CALLS:
                raise Rejected("invalid_code", reason="forbidden_call", name=target.id,
                               line=int(node.lineno),
                               next_action="一次性代码不允许文件、进程或动态执行调用。")
        elif isinstance(node, ast.Attribute):
            if node.attr in FORBIDDEN_ATTRS:
                raise Rejected("invalid_code", reason="forbidden_attribute", name=node.attr,
                               line=int(node.lineno))
    return {"entry": "compute", "chars": len(code), "sha256": _sha256_text(code)}


def _validate_args(args):
    if not isinstance(args, dict):
        raise Rejected("invalid_arguments", field="arguments", reason="not_an_object")
    extra = sorted(set(args) - ARG_KEYS)
    if extra:
        raise Rejected("invalid_arguments", field=_clamp_text(extra[0], 32), reason="unknown_field")
    for key in ("request_id", "inputs", "code", "outputs"):
        if key not in args:
            raise Rejected("invalid_arguments", field=key, reason="missing")
    request_id = args["request_id"]
    if not isinstance(request_id, str) or not 1 <= len(request_id) <= 128:
        raise Rejected("invalid_arguments", field="request_id", reason="invalid")
    inputs = args["inputs"]
    if not isinstance(inputs, list) or not 1 <= len(inputs) <= MAX_INPUTS:
        raise Rejected("invalid_arguments", field="inputs", reason="count",
                       min=1, max=MAX_INPUTS)
    outputs = args["outputs"]
    if not isinstance(outputs, list) or not 1 <= len(outputs) <= MAX_OUTPUTS:
        raise Rejected("invalid_arguments", field="outputs", reason="count",
                       min=1, max=MAX_OUTPUTS)
    params = args.get("params", {})
    if params is None:
        params = {}
    if not isinstance(params, dict):
        raise Rejected("invalid_arguments", field="params", reason="not_an_object")
    try:
        encoded = json.dumps(params, ensure_ascii=False)
    except (TypeError, ValueError):
        raise Rejected("invalid_arguments", field="params", reason="not_json") from None
    if len(encoded.encode("utf-8")) > MAX_PARAMS_BYTES:
        raise Rejected("invalid_arguments", field="params", reason="too_large",
                       limit=MAX_PARAMS_BYTES)
    return {"request_id": request_id, "inputs": inputs, "code": args["code"],
            "params": json.loads(encoded), "outputs": outputs}


def _validate_input_struct(inputs):
    normalized = []
    seen = set()
    for index, item in enumerate(inputs):
        if not isinstance(item, dict):
            raise Rejected("invalid_arguments", field=f"inputs[{index}]", reason="not_an_object")
        extra = sorted(set(item) - INPUT_KEYS)
        if extra:
            raise Rejected("invalid_arguments", field=f"inputs[{index}].{_clamp_text(extra[0], 32)}",
                           reason="unknown_field")
        name = item.get("name")
        if not isinstance(name, str) or not NAME_PATTERN.fullmatch(name):
            raise Rejected("invalid_arguments", field=f"inputs[{index}].name", reason="invalid")
        if name in seen:
            raise Rejected("invalid_arguments", field=f"inputs[{index}].name", reason="duplicate")
        seen.add(name)
        kind = item.get("kind")
        if kind not in KINDS:
            raise Rejected("invalid_arguments", field=f"inputs[{index}].kind", reason="invalid")
        clean = {"name": name, "kind": kind}
        for key in ("source_id", "page_id", "result_id", "revision"):
            if key in item:
                value = item[key]
                if not isinstance(value, str) or not value or len(value) > 128:
                    raise Rejected("invalid_arguments", field=f"inputs[{index}].{key}",
                                   reason="invalid")
                clean[key] = value
        if "ranges" in item:
            ranges = item["ranges"]
            if not isinstance(ranges, dict):
                raise Rejected("invalid_arguments", field=f"inputs[{index}].ranges",
                               reason="not_an_object")
            for role, interval in ranges.items():
                if role not in ROLES:
                    raise Rejected("invalid_range", input=name, role=_clamp_text(role, 16),
                                   reason="unknown_role")
                if not isinstance(interval, (list, tuple)) or len(interval) != 2:
                    raise Rejected("invalid_arguments", field=f"inputs[{index}].ranges.{role}",
                                   reason="not_two_values")
            clean["ranges"] = {str(role): list(interval) for role, interval in ranges.items()}
        for key in ("frames", "reference"):
            if key in item:
                value = item[key]
                if (not isinstance(value, list) or not 1 <= len(value) <= 4096
                        or any(not _parse_int(entry) or entry < 0 for entry in value)):
                    raise Rejected("invalid_arguments", field=f"inputs[{index}].{key}",
                                   reason="invalid")
                clean[key] = [int(entry) for entry in value]
        normalized.append(clean)
    return normalized


def _validate_output_declarations(raw_outputs):
    outputs = []
    seen_names = set()
    volume_filenames = {}
    for index, item in enumerate(raw_outputs):
        if not isinstance(item, dict):
            raise Rejected("invalid_arguments", field=f"outputs[{index}]", reason="not_an_object")
        extra = sorted(set(item) - OUTPUT_KEYS)
        if extra:
            raise Rejected("invalid_arguments", field=f"outputs[{index}].{_clamp_text(extra[0], 32)}",
                           reason="unknown_field")
        name = item.get("name")
        if not isinstance(name, str) or not NAME_PATTERN.fullmatch(name):
            raise Rejected("invalid_arguments", field=f"outputs[{index}].name", reason="invalid")
        if name in seen_names:
            raise Rejected("invalid_arguments", field=f"outputs[{index}].name", reason="duplicate")
        seen_names.add(name)
        kind = item.get("kind")
        if kind not in KINDS:
            raise Rejected("invalid_arguments", field=f"outputs[{index}].kind", reason="invalid")
        unit = item.get("unit", "")
        if unit is None:
            unit = ""
        if (not isinstance(unit, str) or len(unit) > 32
                or any(ord(ch) < 32 for ch in unit)):
            raise Rejected("invalid_arguments", field=f"outputs[{index}].unit", reason="invalid")
        axes = item.get("axes")
        if not isinstance(axes, list) or not axes or len(axes) > 4 or any(
                not isinstance(axis, str) or not axis or len(axis) > 32 for axis in axes):
            raise Rejected("contract_violation", reason="axes", output=name,
                           expected_count=AXES_COUNT[kind],
                           next_action="每个输出必须声明 axes 列表，列出它所沿的输入轴角色。")
        if len(axes) != AXES_COUNT[kind]:
            raise Rejected("contract_violation", reason="axes", output=name,
                           expected_count=AXES_COUNT[kind], actual_count=len(axes))
        if len(set(axes)) != len(axes):
            raise Rejected("contract_violation", reason="duplicate_axis", output=name,
                           axes=list(axes))
        if kind in VOLUME_KINDS:
            wanted = set(VOLUME_KINDS[kind])
            if set(axes) != wanted:
                raise Rejected("contract_violation", reason="invalid_axes", output=name,
                               expected=list(VOLUME_KINDS[kind]), actual=list(axes))
        filename = item.get("filename")
        if filename is not None:
            if not isinstance(filename, str) or not FILENAME_PATTERN.fullmatch(filename):
                raise Rejected("invalid_arguments", field=f"outputs[{index}].filename",
                               reason="invalid")
        if kind in VOLUME_KINDS:
            if not filename:
                raise Rejected("contract_violation", reason="missing_filename", output=name,
                               next_action="三维/四维输出必须声明 filename（.npz），保存为新文件。")
            if filename in volume_filenames:
                raise Rejected("contract_violation", reason="duplicate_filename", output=name,
                               filename=filename, other=volume_filenames[filename])
            volume_filenames[filename] = name
        outputs.append({"index": index, "name": name, "kind": kind, "unit": unit,
                        "axes": list(axes), "filename": filename or ""})
    return outputs


# ---------------------------------------------------------------------------
# Metadata helpers for input planning (no measured data values)
# ---------------------------------------------------------------------------
def _role_for_key(key):
    text = str(key or "")
    return {"delay": "T", "time": "T", "T": "T", "X": "X", "Y": "Y", "E": "E"}.get(
        text, text or "x")


def _make_axis(role, values, unit, label, *, index_range=None, indices=None):
    array = np.asarray(values, dtype=np.float64).ravel().copy()
    if array.size == 0:
        raise Rejected("input_unavailable", reason="empty_axis", axis=str(role))
    if not np.isfinite(array).all():
        raise Rejected("input_unavailable", reason="nonfinite_axis", axis=str(role))
    if indices is None:
        idx = np.arange(array.size, dtype=np.int64)
    else:
        idx = np.asarray(indices, dtype=np.int64).ravel().copy()
        if idx.size != array.size:
            raise Rejected("input_unavailable", reason="indices_mismatch", axis=str(role))
    if index_range is None:
        index_range = [int(idx.min()), int(idx.max())]
    axis = {"role": str(role), "values": array, "indices": idx,
            "unit": str(unit or "").strip(), "label": str(label or ""),
            "size": int(array.size),
            "index_range": [int(index_range[0]), int(index_range[1])]}
    axis["direction"] = _direction(array)
    return axis


def _synthetic_array(shape):
    size = int(math.prod(shape)) if shape else 1
    if size == 0:
        return np.zeros(shape, dtype=np.float64)
    index = np.arange(size, dtype=np.float64)
    values = 1.0 + 0.01 * np.sin(index * 0.37) + 0.001 * np.mod(index, 5)
    return values.reshape(shape)


def _synthetic_axes(axes):
    result = []
    for axis in axes:
        count = int(axis["size"])
        values = (np.linspace(1.0, 2.0, count, dtype=np.float64) if count > 1
                  else np.array([1.0], dtype=np.float64))
        if axis.get("direction") == "decreasing" and count > 1:
            values = values[::-1].copy()
        clone = dict(axis)
        clone["values"] = values
        clone["indices"] = np.array(axis["indices"], dtype=np.int64, copy=True)
        clone["direction"] = _direction(values)
        result.append(clone)
    return result


def _bounds(value, role, size, *, input_name=""):
    label = "R" if role == "R" else str(role)
    try:
        low, high = value
    except (TypeError, ValueError):
        raise Rejected("invalid_range", input=input_name, role=label,
                       reason="not_two_values") from None
    for item in (low, high):
        if not _parse_int(item):
            raise Rejected("invalid_range", input=input_name, role=label, reason="not_an_index")
    low, high = int(low), int(high)
    if low > high:
        raise Rejected("invalid_range", input=input_name, role=label, reason="reversed",
                       low=low, high=high)
    if low < 0 or high >= size:
        raise Rejected("invalid_range", input=input_name, role=label, reason="out_of_bounds",
                       size=int(size), low=low, high=high)
    return [low, high]


def _apply_ranges_to_axes(axes, ranges, input_name):
    """Slice page-local axes by inclusive index ranges; returns (new_axes, slices, resolved)."""
    if not ranges:
        return list(axes), {}, {}
    slices = {}
    resolved = {}
    new_axes = [dict(axis) for axis in axes]
    for role, interval in ranges.items():
        matches = [index for index, axis in enumerate(new_axes) if axis["role"] == role]
        if not matches:
            raise Rejected("invalid_range", input=input_name, role=str(role),
                           reason="unknown_role")
        if len(matches) > 1:
            raise Rejected("invalid_range", input=input_name, role=str(role),
                           reason="ambiguous_role")
        position = matches[0]
        axis = new_axes[position]
        low, high = _bounds(interval, role, axis["size"], input_name=input_name)
        slices[position] = (low, high)
        resolved[role] = [low, high]
        start = int(axis["index_range"][0]) if axis["indices"].size else 0
        base_indices = np.asarray(axis["indices"], dtype=np.int64)[low:high + 1].copy()
        new_axis = dict(axis)
        new_axis["values"] = np.asarray(axis["values"], dtype=np.float64)[low:high + 1].copy()
        new_axis["indices"] = base_indices
        new_axis["size"] = int(high - low + 1)
        new_axis["index_range"] = [int(base_indices.min()), int(base_indices.max())]
        new_axis["direction"] = _direction(new_axis["values"])
        new_axes[position] = new_axis
    return new_axes, slices, resolved


def _source_core(window, manager, session):
    if manager.is_active(session.session_id):
        core = getattr(window, "core", None)
    else:
        core = (session.state or {}).get("core")
    if core is None or getattr(core, "raw_data", None) is None:
        raise Rejected("input_unavailable", reason="source_unavailable")
    if getattr(core, "axis_assignment", None) is None:
        raise Rejected("input_unavailable", reason="no_axes")
    return core


def _source_meta(window, source_id, input_name):
    manager = getattr(window, "source_manager", None)
    session = manager.get(source_id) if manager is not None else None
    if manager is None or session is None:
        raise Rejected("input_unavailable", input=input_name, reason="source_not_found")
    if manager.is_closing(source_id):
        raise Rejected("input_unavailable", input=input_name, reason="source_closing")
    core = _source_core(window, manager, session)
    assignment = core.axis_assignment
    order = [str(role) for role in assignment.role_order]
    if order[:3] != ["X", "Y", "E"] or order[3:] not in ([], ["T"]) or len(order) not in (3, 4):
        raise Rejected("input_unavailable", input=input_name, reason="axis_order", roles=order)
    roles = list(order)
    raw = core.raw_data
    shape = tuple(int(size) for size in np.shape(raw))
    if "T" in roles:
        if len(shape) != len(roles):
            raise Rejected("input_unavailable", input=input_name, reason="shape",
                           shape=list(shape))
    else:
        if len(shape) != len(roles) + 1 or shape[-1] != 1:
            raise Rejected("input_unavailable", input=input_name, reason="shape",
                           shape=list(shape))
        shape = shape[:-1]
    units = getattr(core, "coord_units", None) or {}
    sources = getattr(core, "coord_sources", None) or {}
    try:
        from bandscope.core.axis_assignment import ROLE_LABELS
    except Exception:
        ROLE_LABELS = {"X": "X", "Y": "Y", "E": "E", "T": "T"}
    axes = []
    for position, role in enumerate(roles):
        key = "delay" if role == "T" else role
        coords = core.coords.get(key) if isinstance(getattr(core, "coords", None), dict) else None
        if coords is None:
            raise Rejected("input_unavailable", input=input_name, reason="missing_coordinate",
                           axis=role)
        values = np.array(coords, dtype=np.float64, copy=True).reshape(-1)
        if values.size != shape[position] or not np.isfinite(values).all():
            raise Rejected("input_unavailable", input=input_name, reason="coordinate_mismatch",
                           axis=role, size=int(values.size), length=int(shape[position]))
        label = str(getattr(core, "scan_name", "") or "") if role == "T" else str(ROLE_LABELS[role])
        axes.append(_make_axis(role, values, units.get(key) or "", label))
    return {"session": session, "core": core, "roles": roles, "shape": shape,
            "axes": axes, "sources": {role: str(sources.get("delay" if role == "T" else role) or "")
                                      for role in roles}}


# ---------------------------------------------------------------------------
# Input planning: curve, curves, map2d
# ---------------------------------------------------------------------------
def _page_axis_unit(spec, core, key, *, plugin=False):
    lookup = "delay" if str(key) in ("delay", "T") else str(key)
    params = spec.params if isinstance(getattr(spec, "params", None), dict) else {}
    frozen = params.get("source_coord_units")
    if isinstance(frozen, dict):
        value = frozen.get(key)
        if value is None:
            value = frozen.get(lookup)
        if isinstance(value, str) and value.strip():
            return value.strip()
    if plugin:
        return ""
    core_units = getattr(core, "coord_units", None) or {}
    value = core_units.get(key)
    if value is None:
        value = core_units.get(lookup)
    return str(value or "").strip()


def _find_temporary(window, result_id, authorized, source_id_hint="", input_name=""):
    grants = getattr(window, "__dict__", {}).get("_analysis_grants")
    if not grants:
        return None
    for grant in list(grants):
        try:
            if result_id not in getattr(grant, "results", {}):
                continue
            item = grant.results[result_id]
            origin = None
            versions = getattr(getattr(grant, "memory", None), "versions", {})
            parts = versions.get(getattr(item, "revision", None))
            if isinstance(parts, dict) and isinstance(parts.get("target"), (list, tuple)) \
                    and len(parts["target"]) >= 1:
                origin = str(parts["target"][0])
            if origin is not None and origin not in authorized:
                raise Rejected("not_authorized", input=input_name, field="result_id")
            if source_id_hint and origin is not None and origin != source_id_hint:
                raise Rejected("input_unavailable", input=input_name, reason="source_mismatch",
                               field="result_id")
            if origin is None and not (set(getattr(grant, "sources", ())) & set(authorized)):
                continue
            return (grant, item, origin or source_id_hint)
        except Rejected:
            raise
        except Exception:
            continue
    return None


def _page_target(window, item, authorized):
    """Resolve a page reference to an authorised target without reading measured values."""
    name = item["name"]
    manager = getattr(window, "source_manager", None)
    if manager is None:
        raise Rejected("input_unavailable", input=name, reason="no_workspace")
    page_id = item.get("page_id")
    result_id = item.get("result_id")
    source_hint = item.get("source_id", "")
    if source_hint and source_hint not in authorized:
        raise Rejected("not_authorized", input=name, field="source_id")
    owner = None
    if page_id:
        owner = manager.owner_of(page_id)
        if owner is None:
            raise Rejected("input_unavailable", input=name, field="page_id",
                           reason="page_not_found")
    elif result_id:
        owner = manager.owner_of(result_id)
        if owner is not None:
            page_id = result_id
    if owner is not None:
        if owner not in authorized:
            raise Rejected("not_authorized", input=name, field="page_id")
        if source_hint and source_hint != owner:
            raise Rejected("input_unavailable", input=name, reason="source_mismatch")
        if result_id and manager.owner_of(result_id) is None:
            temporary = _find_temporary(window, result_id, authorized, owner, name)
            if temporary is not None:
                grant, item_tmp, origin_source = temporary
                return {"temporary": (grant, item_tmp), "source_id": origin_source or owner,
                        "page_id": page_id, "spec": None, "result_id": result_id}
            raise Rejected("input_unavailable", input=name, field="result_id",
                           reason="result_not_found")
        try:
            from bandscope.app.analysis_operations import EdcAnalysisRequest, resolve_target
            target = resolve_target(window, EdcAnalysisRequest(owner, page_id))
        except Exception as error:
            code = str(getattr(error, "code", "source_unavailable"))
            raise Rejected("input_unavailable", input=name, reason=code) from None
        return {"target": target, "source_id": owner, "page_id": page_id,
                "spec": target.spec, "result_id": result_id or ""}
    if result_id:
        temporary = _find_temporary(window, result_id, authorized, source_hint, name)
        if temporary is None:
            raise Rejected("input_unavailable", input=name, field="result_id",
                           reason="result_not_found")
        grant, item_tmp, origin_source = temporary
        return {"temporary": (grant, item_tmp), "source_id": origin_source or source_hint,
                "page_id": "", "spec": None, "result_id": result_id}
    raise Rejected("input_unavailable", input=name, reason="no_target",
                   next_action="请提供 page_id（或 result_id）以及已授权的 source_id。")


def _plan_measurement_curve(plan_ctx, item, name, kind):
    grant, temporary = plan_ctx["temporary"]
    if kind != "curve":
        raise Rejected("input_unavailable", input=name, reason="not_a_curve_group")
    expires = float(getattr(temporary, "expires", 0) or 0)
    if expires and expires <= time.monotonic():
        raise Rejected("input_unavailable", input=name, reason="result_expired")
    result = getattr(temporary, "result", None)
    coordinates = getattr(result, "coordinates", None)
    values = getattr(result, "values", None)
    if coordinates is None or values is None:
        raise Rejected("input_unavailable", input=name, reason="not_a_curve")
    x = np.asarray(coordinates, dtype=np.float64).ravel()
    y_shape = np.shape(values)
    if len(y_shape) != 1 or y_shape[0] != x.size:
        raise Rejected("input_unavailable", input=name, reason="not_a_curve")
    summary = getattr(result, "summary", {}) or {}
    axis_key = str(summary.get("axis") or "")
    role = _role_for_key(axis_key) if axis_key else "x"
    if axis_key == "delay":
        role = "T"
    core_units = {}
    source_id = plan_ctx.get("source_id") or ""
    manager = getattr(plan_ctx["window"], "source_manager", None)
    session = manager.get(source_id) if manager and source_id else None
    if session is not None:
        try:
            core = _source_core(plan_ctx["window"], manager, session)
            core_units = getattr(core, "coord_units", None) or {}
        except Rejected:
            core_units = {}
    lookup = "delay" if axis_key == "delay" else axis_key
    unit = str(core_units.get(axis_key) or core_units.get(lookup) or "").strip()
    label = axis_key or ""
    bounds = (summary.get("indices") or {}).get(axis_key)
    index_range = None
    if isinstance(bounds, (list, tuple)) and len(bounds) == 2 and all(_parse_int(v) for v in bounds):
        index_range = [int(bounds[0]), int(bounds[1])]
    axes = [_make_axis(role, x, unit, label, index_range=index_range)]
    axes, slices, resolved = _apply_ranges_to_axes(axes, item.get("ranges"), name)
    revision = str(getattr(temporary, "revision", "") or _digest_value(
        {"items": [_meta_value(summary), float(x[0]) if x.size else 0.0, int(x.size)]}))
    return {
        "name": name, "kind": kind, "source_id": source_id,
        "page_id": plan_ctx.get("page_id") or "",
        "result_id": plan_ctx["result_id"], "revision": revision,
        "axes": axes, "shape": (int(axes[0]["size"]),), "labels": None,
        "reference_axes": None, "reference_shape": None,
        "ranges": resolved, "frames": None, "reference_indices": None,
        "loader": {"type": "measurement", "temporary": temporary, "slices": slices},
        "plan_axes": axes, "plan_shape": (int(axes[0]["size"]),),
    }


def _curve_role_from_page(spec, base, params, core, page_kind):
    is_plugin = page_kind in ("plugin_curve", "plugin_curves")
    key = ""
    if isinstance(base, dict) and base.get("x_axis_key"):
        key = str(base["x_axis_key"])
    if not key:
        try:
            from bandscope.core.result_1d import SOURCE_KIND_AXIS_KEYS, resolve_1d_axis_key
            context = {"xlabel": (base or {}).get("xlabel", "") if isinstance(base, dict) else "",
                       "page_kind": page_kind, "source_curve_kind": params.get("comparison_kind")}
            key = str(resolve_1d_axis_key(context, spec=spec) or "")
        except Exception:
            key = ""
    role = _role_for_key(key) if key else "x"
    unit = _page_axis_unit(spec, core, key, plugin=is_plugin) if key else ""
    label = str((base or {}).get("xlabel") or "") if isinstance(base, dict) else ""
    return role, unit, label, key


def _plan_page_curve_like(plan_ctx):
    name, item, kind = plan_ctx["name"], plan_ctx["item"], plan_ctx["kind"]
    spec = plan_ctx["spec"]
    params = spec.params if isinstance(getattr(spec, "params", None), dict) else {}
    page_kind = str(getattr(spec, "page_kind", "") or "")
    core = plan_ctx["core"]
    if page_kind == "plugin_curves":
        curves_spec = params.get("curves")
        series = curves_spec.get("series") if isinstance(curves_spec, dict) else None
        if not isinstance(series, list) or not series:
            raise Rejected("input_unavailable", input=name, reason="invalid_snapshot")
        first = series[0] if isinstance(series[0], dict) else {}
        try:
            x = np.asarray(first.get("x_data"), dtype=np.float64).ravel()
        except (TypeError, ValueError):
            raise Rejected("input_unavailable", input=name, reason="invalid_snapshot") from None
        if x.size == 0:
            raise Rejected("input_unavailable", input=name, reason="invalid_snapshot")
        base = {"xlabel": curves_spec.get("xlabel", "") if isinstance(curves_spec, dict) else ""}
        role, unit, label, _key = _curve_role_from_page(spec, base, params, core, page_kind)
        count = len(series)
        if count > MAX_CURVES:
            raise Rejected("input_unavailable", input=name, reason="too_many_curves",
                           limit=MAX_CURVES)
        labels = [str((entry or {}).get("label") or f"曲线 {index + 1}")
                  for index, entry in enumerate(series)]
        if kind == "curve":
            if count != 1:
                raise Rejected("input_unavailable", input=name, reason="not_a_curve",
                               next_action="该页是曲线组，请把输入种类设为 curves。")
            shape = (int(x.size),)
        else:
            shape = (int(count), int(x.size))
        axes = [_make_axis(role, x, unit, label)]
        axes, slices, resolved = _apply_ranges_to_axes(axes, item.get("ranges"), name)
        if kind == "curve":
            shape = (axes[0]["size"],)
        else:
            shape = (count, axes[0]["size"])
        return {"axes_full": axes, "shape": shape, "labels": labels, "slices": slices,
                "ranges": resolved, "unit_key": _key, "core": core}
    if page_kind == "plugin_curve":
        base = params.get("base_curve")
        if not isinstance(base, dict):
            raise Rejected("input_unavailable", input=name, reason="invalid_snapshot")
        try:
            x = np.asarray(base.get("x_data"), dtype=np.float64).ravel()
        except (TypeError, ValueError):
            raise Rejected("input_unavailable", input=name, reason="invalid_snapshot") from None
        if x.size == 0:
            raise Rejected("input_unavailable", input=name, reason="invalid_snapshot")
        role, unit, label, key = _curve_role_from_page(spec, base, params, core, page_kind)
        axes = [_make_axis(role, x, unit, label)]
        axes, slices, resolved = _apply_ranges_to_axes(axes, item.get("ranges"), name)
        shape = ((axes[0]["size"],) if kind == "curve" else (1, axes[0]["size"]))
        return {"axes_full": axes, "shape": shape, "labels": None, "slices": slices,
                "ranges": resolved, "unit_key": key, "core": core}
    if isinstance(params.get("base_curve"), dict):
        base = params.get("base_curve")
        overlays = [entry for entry in (params.get("overlay_curves") or [])
                    if isinstance(entry, dict)]
        entries = [base] + overlays
        try:
            x = np.asarray(base.get("x_data"), dtype=np.float64).ravel()
        except (TypeError, ValueError):
            raise Rejected("input_unavailable", input=name, reason="invalid_snapshot") from None
        if x.size == 0:
            raise Rejected("input_unavailable", input=name, reason="invalid_snapshot")
        count = len(entries)
        if count > MAX_CURVES:
            raise Rejected("input_unavailable", input=name, reason="too_many_curves",
                           limit=MAX_CURVES)
        role, unit, label, key = _curve_role_from_page(spec, base, params, core, page_kind)
        labels = [str(entry.get("label") or f"曲线 {index + 1}")
                  for index, entry in enumerate(entries)]
        if kind == "curve" and count != 1:
            raise Rejected("input_unavailable", input=name, reason="not_a_curve",
                           next_action="该页有多条曲线，请把输入种类设为 curves。")
        axes = [_make_axis(role, x, unit, label)]
        axes, slices, resolved = _apply_ranges_to_axes(axes, item.get("ranges"), name)
        shape = ((axes[0]["size"],) if kind == "curve" else (count, axes[0]["size"]))
        return {"axes_full": axes, "shape": shape, "labels": labels, "slices": slices,
                "ranges": resolved, "unit_key": key, "core": core}
    if page_kind == "slice_dos":
        frozen = params.get("measured_scan")
        if isinstance(frozen, dict) and frozen.get("x") is not None:
            try:
                x = np.asarray(frozen.get("x"), dtype=np.float64).ravel()
            except (TypeError, ValueError):
                raise Rejected("input_unavailable", input=name, reason="invalid_snapshot") from None
        else:
            coords = getattr(core, "coords", {}) or {}
            if "delay" not in coords:
                raise Rejected("input_unavailable", input=name, reason="no_scan_axis")
            x = np.asarray(coords["delay"], dtype=np.float64).ravel()
        if x.size == 0:
            raise Rejected("input_unavailable", input=name, reason="invalid_snapshot")
        role = "T"
        unit = _page_axis_unit(spec, core, "delay")
        label = str(getattr(core, "scan_name", "") or "T")
        axes = [_make_axis(role, x, unit, label)]
        axes, slices, resolved = _apply_ranges_to_axes(axes, item.get("ranges"), name)
        shape = ((axes[0]["size"],) if kind == "curve" else (1, axes[0]["size"]))
        return {"axes_full": axes, "shape": shape, "labels": None, "slices": slices,
                "ranges": resolved, "unit_key": "delay", "core": core}
    if page_kind == "energy_dos":
        coords = getattr(core, "coords", {}) or {}
        if "E" not in coords:
            raise Rejected("input_unavailable", input=name, reason="missing_coordinate")
        x = np.asarray(coords["E"], dtype=np.float64).ravel()
        role = "E"
        unit = _page_axis_unit(spec, core, "E")
        label = "E"
        axes = [_make_axis(role, x, unit, label)]
        axes, slices, resolved = _apply_ranges_to_axes(axes, item.get("ranges"), name)
        shape = ((axes[0]["size"],) if kind == "curve" else (1, axes[0]["size"]))
        return {"axes_full": axes, "shape": shape, "labels": None, "slices": slices,
                "ranges": resolved, "unit_key": "E", "core": core}
    raise Rejected("input_unavailable", input=name, reason="unsupported_page_kind",
                   page_kind=page_kind,
                   next_action="仅支持 1D 曲线结果页、插件曲线/曲线组/二维结果页和轴积分二维页。")


def _plan_page_map2d(plan_ctx):
    name, item = plan_ctx["name"], plan_ctx["item"]
    spec = plan_ctx["spec"]
    params = spec.params if isinstance(getattr(spec, "params", None), dict) else {}
    page_kind = str(getattr(spec, "page_kind", "") or "")
    core = plan_ctx["core"]
    target = plan_ctx["target"]
    if page_kind == "plugin_map":
        snapshot = params.get("map")
        if not isinstance(snapshot, dict):
            raise Rejected("input_unavailable", input=name, reason="invalid_snapshot")
        try:
            x = np.asarray(snapshot.get("x"), dtype=np.float64).ravel()
            y = np.asarray(snapshot.get("y"), dtype=np.float64).ravel()
        except (TypeError, ValueError):
            raise Rejected("input_unavailable", input=name, reason="invalid_snapshot") from None
        if x.size == 0 or y.size == 0:
            raise Rejected("input_unavailable", input=name, reason="invalid_snapshot")
        axes = [
            _make_axis("X", x, snapshot.get("x_unit", ""), snapshot.get("xlabel", "")),
            _make_axis("Y", y, snapshot.get("y_unit", ""), snapshot.get("ylabel", "")),
        ]
        axes, slices, resolved = _apply_ranges_to_axes(axes, item.get("ranges"), name)
        shape = (axes[0]["size"], axes[1]["size"])
        return {"axes_full": axes, "shape": shape, "labels": None, "slices": slices,
                "ranges": resolved, "core": core}
    if page_kind in ("axis_integral", "axis_integral_crop"):
        try:
            from bandscope.app.agent_worker import page_axes as worker_page_axes
            meta = worker_page_axes(plan_ctx["window"], target)
        except Rejected as exc:
            raise Rejected("input_unavailable", input=name,
                           reason=str(exc.code or "unsupported_page_kind")) from None
        except Exception:
            raise Rejected("input_unavailable", input=name,
                           reason="unsupported_page_kind") from None
        coords = getattr(core, "coords", {}) or {}
        x_key, y_key = str(meta["x_key"]), str(meta["y_key"])
        if x_key not in coords or y_key not in coords:
            raise Rejected("input_unavailable", input=name, reason="missing_coordinate")
        x = np.asarray(coords[x_key], dtype=np.float64).ravel()
        y = np.asarray(coords[y_key], dtype=np.float64).ravel()
        x_slice = (0, x.size - 1)
        y_slice = (0, y.size - 1)
        if page_kind == "axis_integral_crop":
            rect = None
            if params.get("crop_regions") and isinstance(params.get("crop_base_rect"), dict):
                rect = params["crop_base_rect"]
            elif all(key in params for key in ("crop_k_low", "crop_k_up", "crop_e_low", "crop_e_up")):
                rect = {"x_low": params["crop_k_low"], "x_up": params["crop_k_up"],
                        "y_low": params["crop_e_low"], "y_up": params["crop_e_up"]}
            if isinstance(rect, dict):
                try:
                    x_low = max(0, min(int(rect["x_low"]), int(rect["x_up"]), x.size - 1))
                    x_up = min(x.size - 1, max(int(rect["x_low"]), int(rect["x_up"])))
                    y_low = max(0, min(int(rect["y_low"]), int(rect["y_up"]), y.size - 1))
                    y_up = min(y.size - 1, max(int(rect["y_low"]), int(rect["y_up"])))
                    if x_low <= x_up and y_low <= y_up:
                        x_slice, y_slice = (x_low, x_up), (y_low, y_up)
                except (KeyError, TypeError, ValueError):
                    pass
        x = x[x_slice[0]:x_slice[1] + 1]
        y = y[y_slice[0]:y_slice[1] + 1]
        x_indices = np.arange(x_slice[0], x_slice[1] + 1, dtype=np.int64)
        y_indices = np.arange(y_slice[0], y_slice[1] + 1, dtype=np.int64)
        x_unit = _page_axis_unit(spec, core, x_key) or str(meta.get("x_unit") or "").strip()
        y_unit = _page_axis_unit(spec, core, y_key) or str(meta.get("y_unit") or "").strip()
        x_label = str(meta.get("x_label") or x_key)
        y_label = str(meta.get("y_label") or y_key)
        axes = [
            _make_axis(_role_for_key(x_key), x, x_unit, x_label,
                       index_range=x_slice, indices=x_indices),
            _make_axis(_role_for_key(y_key), y, y_unit, y_label,
                       index_range=y_slice, indices=y_indices),
        ]
        axes, slices, resolved = _apply_ranges_to_axes(axes, item.get("ranges"), name)
        shape = (axes[0]["size"], axes[1]["size"])
        return {"axes_full": axes, "shape": shape, "labels": None, "slices": slices,
                "ranges": resolved, "core": core}
    raise Rejected("input_unavailable", input=name, reason="unsupported_page_kind",
                   page_kind=page_kind,
                   next_action="仅支持轴积分二维页与插件二维结果页作为 map2d 输入。")


def _plan_page(window, raw_item, kind, authorized):
    name = raw_item["name"]
    item = {"name": name, "kind": kind, **raw_item}
    for field in ("frames", "reference"):
        if item.get(field) is not None:
            raise Rejected("invalid_arguments", field=field, reason="only_for_volume_input",
                           next_action="frames/reference 只适用于 volume3d/volume4d 输入。")
    plan_ctx = {"window": window, "name": name, "item": item, "kind": kind}
    resolved = _page_target(window, item, authorized)
    plan_ctx.update(resolved)
    if resolved.get("temporary") is not None:
        plan = _plan_measurement_curve(plan_ctx, item, name, kind)
        plan["loader"]["grant"] = resolved["temporary"][0]
        supplied = item.get("revision")
        if supplied is not None and str(supplied) != str(plan["revision"]):
            dig = _digest_value({"kind": "measurement", "revision": plan["revision"],
                                 "axes": [_axis_digest(axis) for axis in plan["axes"]]})
            if str(supplied) != dig:
                raise Rejected("stale_revision", input=name, field="revision",
                               current_revision=plan["revision"],
                               next_action="重新读取结果后使用当前 revision，或省略 revision。")
        plan.update({"source_id": resolved["source_id"], "page_id": "", "result_id": resolved["result_id"]})
        return plan
    spec = resolved["spec"]
    plan_ctx["spec"] = spec
    plan_ctx["core"] = _source_core(window, getattr(window, "source_manager"),
                                    resolved["target"].session)
    if kind == "map2d":
        branch = _plan_page_map2d(plan_ctx)
    else:
        branch = _plan_page_curve_like(plan_ctx)
    axes = branch["axes_full"]
    revision = _digest_value({
        "kind": "page", "source_id": resolved["source_id"], "page_id": resolved["page_id"],
        "page_kind": str(getattr(spec, "page_kind", "") or ""),
        "data_scope_id": str(getattr(spec, "data_scope_id", "") or ""),
        "params": _meta_value(spec.params if isinstance(getattr(spec, "params", None), dict) else {}),
        "axes": [_axis_digest(axis) for axis in axes],
        "shape": list(branch["shape"]),
    })
    supplied = item.get("revision")
    if supplied is not None and str(supplied) != revision:
        accepted = _grant_revisions(window, resolved["source_id"], resolved["page_id"])
        if str(supplied) not in accepted:
            raise Rejected("stale_revision", input=name, field="revision",
                           current_revision=revision,
                           next_action="重新核对页面后使用当前 revision，或省略 revision。")
    plan = {
        "name": name, "kind": kind, "source_id": resolved["source_id"],
        "page_id": resolved["page_id"], "result_id": resolved.get("result_id", ""),
        "revision": revision, "axes": axes, "shape": tuple(branch["shape"]),
        "labels": branch.get("labels"), "reference_axes": None, "reference_shape": None,
        "ranges": branch.get("ranges") or {}, "frames": None, "reference": None,
        "loader": {"type": "page", "target": resolved["target"], "slices": branch["slices"],
                   "page_kind": str(getattr(spec, "page_kind", "") or "")},
        "plan_axes": axes, "plan_shape": tuple(branch["shape"]),
    }
    _check_input_bytes(plan)
    return plan


def _axis_digest(axis):
    values = np.asarray(axis["values"], dtype=np.float64)
    return {
        "role": axis["role"], "unit": axis["unit"], "label": axis["label"],
        "size": int(axis["size"]),
        "values": hashlib.sha256(values.tobytes()).hexdigest()[:24],
    }


def _grant_revisions(window, source_id, page_id):
    """The live AgentSession describe revisions for a page, when a session grants it."""
    if not page_id:
        return set()
    grants = getattr(window, "__dict__", {}).get("_analysis_grants")
    if not grants:
        return set()
    revisions = set()
    try:
        from bandscope.app.analysis_operations import EdcAnalysisRequest, resolve_target
    except Exception:
        return revisions
    for grant in list(grants):
        try:
            if not getattr(grant, "active", False):
                continue
            if source_id not in getattr(grant, "sources", ()):
                continue
            target = resolve_target(window, EdcAnalysisRequest(source_id, page_id))
            controller = getattr(window, "selection_controller", None)
            record = getattr(controller, "page_selections", None)
            entries = {}
            if record is not None and hasattr(record, "entries_for_page"):
                entries = {str(entry.selection_id): entry
                           for entry in record.entries_for_page(page_id)}
            described = grant._describe(target, entries)
            if isinstance(described, dict) and described.get("revision"):
                revisions.add(str(described["revision"]))
        except Exception:
            continue
    return revisions


def _check_input_bytes(plan):
    axes = plan.get("axes") or []
    data_bytes = int(math.prod(plan.get("shape") or (0,))) * 8
    coord_bytes = sum(int(axis["size"]) * 8 + int(axis["size"]) * 8 for axis in axes)
    ref_bytes = 0
    if plan.get("reference_shape") is not None:
        ref_bytes += int(math.prod(plan["reference_shape"])) * 8
        for axis in plan.get("reference_axes") or []:
            ref_bytes += int(axis["size"]) * 8 * 2
    total = data_bytes + coord_bytes + ref_bytes
    if total > MAX_INPUT_BYTES:
        raise Rejected("input_too_large", input=plan["name"], bytes=int(total),
                       limit=int(MAX_INPUT_BYTES),
                       next_action="缩小 ranges/frames 或改用更小的输入范围。")
    plan["estimated_bytes"] = int(total)


# ---------------------------------------------------------------------------
# Input planning: volume3d / volume4d
# ---------------------------------------------------------------------------
def _plan_volume(window, raw_item, kind, authorized):
    name = raw_item["name"]
    item = {"name": name, "kind": kind, **raw_item}
    source_id = item.get("source_id")
    if not source_id:
        raise Rejected("invalid_arguments", field="source_id", reason="missing")
    if source_id not in authorized:
        raise Rejected("not_authorized", input=name, field="source_id")
    manager = getattr(window, "source_manager", None)
    page_hint = item.get("page_id")
    if page_hint:
        owner = manager.owner_of(page_hint) if manager is not None else None
        if owner is None:
            raise Rejected("input_unavailable", input=name, field="page_id",
                           reason="page_not_found")
        if owner not in authorized:
            raise Rejected("not_authorized", input=name, field="page_id")
        if owner != source_id:
            raise Rejected("input_unavailable", input=name, reason="source_mismatch")
    meta = _source_meta(window, source_id, name)
    roles, full_shape, full_axes = meta["roles"], meta["shape"], meta["axes"]
    expected_roles = list(VOLUME_KINDS[kind])
    if list(roles) != expected_roles:
        raise Rejected("input_unavailable", input=name, reason="kind_mismatch",
                       expected=list(expected_roles), actual=list(roles),
                       next_action="三维来源用 volume3d，含扫描轴的来源用 volume4d。")
    sizes = {axis["role"]: int(axis["size"]) for axis in full_axes}
    ranges = item.get("ranges") or {}
    chosen = {role: [0, sizes[role] - 1] for role in roles}
    for role, interval in ranges.items():
        if role not in sizes:
            raise Rejected("invalid_range", input=name, role=str(role), reason="unknown_role")
        chosen[role] = _bounds(interval, role, sizes[role], input_name=name)
    axes = []
    for full in full_axes:
        role = full["role"]
        low, high = chosen[role]
        values = np.asarray(full["values"], dtype=np.float64)[low:high + 1].copy()
        indices = np.arange(low, high + 1, dtype=np.int64)
        axes.append(_make_axis(role, values, full["unit"], full["label"],
                               index_range=[low, high], indices=indices))
    frames = item.get("frames")
    reference = item.get("reference")
    reference_axes = None
    reference_shape = None
    actual_frames = None
    actual_reference = None
    if kind == "volume3d":
        if frames is not None or reference is not None:
            raise Rejected("invalid_range", input=name, role="T", reason="no_scan_axis",
                           next_action="三维来源没有扫描轴，不能使用 frames 或 reference。")
    else:
        t_axis = axes[3]
        base_count = int(t_axis["size"])
        base_low = int(t_axis["index_range"][0])
        base_values = np.asarray(t_axis["values"], dtype=np.float64)

        def pick(selection, role_name):
            if selection is None:
                return list(range(base_count))
            if (not isinstance(selection, list) or not selection
                    or any(not _parse_int(entry) or not 0 <= int(entry) < base_count
                           for entry in selection)
                    or len(set(int(entry) for entry in selection)) != len(selection)):
                raise Rejected("invalid_range", input=name, role=role_name, reason="frames",
                               size=base_count)
            return [int(entry) for entry in selection]

        offsets = pick(frames, "T")
        frame_indices = [base_low + offset for offset in offsets]
        frame_values = base_values[offsets]
        axes[3] = _make_axis("T", frame_values, t_axis["unit"], t_axis["label"],
                             index_range=[min(frame_indices), max(frame_indices)],
                             indices=frame_indices)
        actual_frames = [int(index) for index in frame_indices]
        if reference is not None:
            ref_offsets = pick(reference, "R")
            ref_indices = [base_low + offset for offset in ref_offsets]
            ref_values = base_values[ref_offsets]
            ref_axis = _make_axis("T", ref_values, t_axis["unit"], t_axis["label"],
                                  index_range=[min(ref_indices), max(ref_indices)],
                                  indices=ref_indices)
            reference_axes = [dict(axis) for axis in axes[:3]] + [ref_axis]
            reference_shape = tuple(int(axis["size"]) for axis in reference_axes)
            actual_reference = [int(index) for index in ref_indices]
    shape = tuple(int(axis["size"]) for axis in axes)
    revision = _digest_value({
        "kind": "source", "source_id": source_id, "session_id": meta["session"].session_id,
        "roles": roles, "shape": list(full_shape),
        "axes": [_axis_digest(axis) for axis in full_axes],
        "units": [axis["unit"] for axis in full_axes],
    })
    supplied = item.get("revision")
    if supplied is not None and str(supplied) != revision:
        page_id = item.get("page_id") or getattr(meta["session"], "home_page_id", "") or ""
        accepted = _grant_revisions(window, source_id, page_id) if page_id else set()
        if str(supplied) not in accepted:
            raise Rejected("stale_revision", input=name, field="revision",
                           current_revision=revision,
                           next_action="重新核对来源后使用当前 revision，或省略 revision。")
    plan = {
        "name": name, "kind": kind, "source_id": source_id,
        "page_id": item.get("page_id", ""), "result_id": "",
        "revision": revision, "axes": axes, "shape": shape, "labels": None,
        "reference_axes": reference_axes, "reference_shape": reference_shape,
        "ranges": {role: list(chosen[role]) for role in roles},
        "frames": actual_frames, "reference_indices": actual_reference,
        "loader": {"type": "volume", "ranges": ranges, "frames": frames,
                   "reference": reference},
        "plan_axes": [dict(axis) for axis in axes], "plan_shape": shape,
        "role_order": roles, "reference_indices": actual_reference,
    }
    _check_input_bytes(plan)
    return plan


def _plan_inputs(window, raw_inputs, authorized):
    plans = []
    for raw in raw_inputs:
        kind = raw["kind"]
        if kind in ("curve", "curves", "map2d"):
            plans.append(_plan_page(window, raw, kind, authorized))
        else:
            plans.append(_plan_volume(window, raw, kind, authorized))
    return plans


# ---------------------------------------------------------------------------
# Authorised loading (after synthetic contract validation)
# ---------------------------------------------------------------------------
def _load_measurement(plan):
    temporary = plan["loader"]["temporary"]
    expires = float(getattr(temporary, "expires", 0) or 0)
    if expires and expires <= time.monotonic():
        raise Rejected("input_unavailable", input=plan["name"], reason="result_expired")
    result = getattr(temporary, "result", None)
    y = np.array(result.values, dtype=np.float64, copy=True).ravel()
    axes = [dict(axis) for axis in plan["axes"]]
    slices = plan["loader"].get("slices") or {}
    if slices:
        low, high = slices.get(0, (0, y.size - 1))
        y = y[low:high + 1]
    if y.shape != tuple(plan["shape"]):
        raise Rejected("input_unavailable", input=plan["name"], reason="shape_changed",
                       expected=list(plan["shape"]), actual=[int(y.size)])
    return {"data": np.ascontiguousarray(y, dtype=np.float64), "axes": axes, "labels": None}


def _load_page(window, plan):
    loader = plan["loader"]
    target = loader["target"]
    try:
        from bandscope.app.analysis_operations import runtime_for
        runtime = runtime_for(window, target)
        context = runtime._compute_render_context(target.spec)
    except Exception as error:
        code = str(getattr(error, "code", "render_unavailable"))
        raise Rejected("input_unavailable", input=plan["name"], reason=code) from None
    if not isinstance(context, dict):
        raise Rejected("input_unavailable", input=plan["name"], reason="render_unavailable")
    spec = target.spec
    params = spec.params if isinstance(getattr(spec, "params", None), dict) else {}
    page_kind = str(getattr(spec, "page_kind", "") or "")
    kind = plan["kind"]
    try:
        core = _source_core(window, getattr(window, "source_manager"), target.session)
    except Rejected:
        core = None
    slices = loader.get("slices") or {}
    if kind in ("curve", "curves"):
        view = context.get("view")
        labels = None
        if view == "1d":
            x_raw = context.get("x_data")
            y_raw = context.get("y_data")
            if x_raw is None or y_raw is None:
                raise Rejected("input_unavailable", input=plan["name"], reason="render_unavailable")
            curves = [(x_raw, y_raw, None)]
            if kind == "curves":
                labels = [str(context.get("title") or plan["name"])]
        elif view == "1d_comparison":
            entries = context.get("curves") or []
            if not isinstance(entries, (list, tuple)) or not entries:
                raise Rejected("input_unavailable", input=plan["name"], reason="render_unavailable")
            curves = [(entry.get("x_data"), entry.get("y_data"), entry.get("label"))
                      for entry in entries if isinstance(entry, dict)]
            labels = [str(item[2] or f"曲线 {index + 1}")
                      for index, item in enumerate(curves)]
        else:
            raise Rejected("input_unavailable", input=plan["name"], reason="unsupported_page_kind")
        if kind == "curve" and len(curves) != 1:
            raise Rejected("input_unavailable", input=plan["name"], reason="not_a_curve",
                           next_action="该页有多条曲线，请把输入种类设为 curves。")
        if len(curves) > MAX_CURVES:
            raise Rejected("input_unavailable", input=plan["name"], reason="too_many_curves")
        x = np.asarray(curves[0][0], dtype=np.float64).ravel()
        if x.size == 0:
            raise Rejected("input_unavailable", input=plan["name"], reason="empty_curve")
        rows = []
        for entry in curves:
            cx = np.asarray(entry[0], dtype=np.float64).ravel()
            cy = np.asarray(entry[1], dtype=np.float64).ravel()
            if cx.size != x.size or not np.array_equal(cx, x):
                raise Rejected("input_unavailable", input=plan["name"],
                               reason="inconsistent_axes",
                               next_action="曲线组必须共用同一条横坐标，请拆成单条曲线或重新生成。")
            if cy.size != cx.size:
                raise Rejected("input_unavailable", input=plan["name"], reason="invalid_curve")
            rows.append(cy)
        if kind == "curve":
            data = np.asarray(rows[0], dtype=np.float64)
        else:
            data = np.vstack(rows).astype(np.float64)
        if labels is not None and kind == "curves":
            labels = labels[:len(rows)]
        context_key = str(context.get("x_axis_key") or "")
        if not context_key:
            try:
                from bandscope.core.result_1d import resolve_1d_axis_key
                context_key = str(resolve_1d_axis_key(context, spec=spec) or "")
            except Exception:
                context_key = ""
        plan_role = plan["axes"][0]["role"]
        role = _role_for_key(context_key) if context_key else plan_role
        if role != plan_role:
            role = plan_role
        is_plugin = page_kind in ("plugin_curve", "plugin_curves")
        unit = _context_unit(context, params, core, context_key, plugin=is_plugin,
                             fallback=plan["axes"][0]["unit"])
        label = str(context.get("xlabel") or plan["axes"][0]["label"] or "")
        low, high = slices.get(0, (0, x.size - 1))
        x_final = x[low:high + 1].copy()
        if kind == "curve":
            data = data[low:high + 1]
        else:
            data = data[:, low:high + 1]
        index_range = [low, high]
        indices = np.arange(low, high + 1, dtype=np.int64)
        if (plan["axes"][0]["size"] == x_final.size
                and np.array_equal(plan["axes"][0]["values"], x_final)):
            index_range = plan["axes"][0]["index_range"]
            indices = np.array(plan["axes"][0]["indices"], dtype=np.int64, copy=True)
        axes = [_make_axis(role, x_final, unit, label,
                           index_range=index_range, indices=indices)]
    elif kind == "map2d":
        view = context.get("view")
        x_start = y_start = 0
        if view == "2d":
            plot_axes = context.get("plot_axes") if isinstance(context.get("plot_axes"), dict) else None
            coords = context.get("coords") if isinstance(context.get("coords"), dict) else None
            if plot_axes is None or coords is None:
                raise Rejected("input_unavailable", input=plan["name"], reason="unsupported_page_kind")
            x_key, y_key = str(plot_axes.get("x_key") or ""), str(plot_axes.get("y_key") or "")
            if x_key not in coords or y_key not in coords:
                raise Rejected("input_unavailable", input=plan["name"], reason="missing_coordinate")
            data_full = np.asarray(context.get("data"), dtype=np.float64)
            x = np.asarray(coords[x_key], dtype=np.float64).ravel()
            y = np.asarray(coords[y_key], dtype=np.float64).ravel()
            bounds = context.get("plot_logical_bounds")
            if isinstance(bounds, dict):
                try:
                    xl, xu = int(bounds["x_low"]), int(bounds["x_up"])
                    yl, yu = int(bounds["y_low"]), int(bounds["y_up"])
                    if 0 <= xl <= xu < x.size and 0 <= yl <= yu < y.size:
                        if xu - xl + 1 == x.size and yu - yl + 1 == y.size:
                            x_start, y_start = xl, yl
                        elif data_full.shape == (xu - xl + 1, yu - yl + 1):
                            x = x[xl:xu + 1].copy()
                            y = y[yl:yu + 1].copy()
                            x_start, y_start = xl, yl
                except (KeyError, TypeError, ValueError):
                    pass
            if data_full.ndim != 2 or data_full.shape != (x.size, y.size):
                raise Rejected("input_unavailable", input=plan["name"], reason="shape_changed",
                               actual=[int(size) for size in data_full.shape])
            x_unit = _context_unit(context, params, core, x_key, plugin=False,
                                   fallback=plan["axes"][0]["unit"])
            y_unit = _context_unit(context, params, core, y_key, plugin=False,
                                   fallback=plan["axes"][1]["unit"])
            x_label = str(plot_axes.get("x_label") or plan["axes"][0]["label"] or x_key)
            y_label = str(plot_axes.get("y_label") or plan["axes"][1]["label"] or y_key)
            x_role, y_role = _role_for_key(x_key), _role_for_key(y_key)
        elif view == "plugin_map":
            x = np.asarray(context.get("x"), dtype=np.float64).ravel()
            y = np.asarray(context.get("y"), dtype=np.float64).ravel()
            data_full = np.asarray(context.get("data"), dtype=np.float64)
            if data_full.ndim != 2 or data_full.shape != (x.size, y.size):
                raise Rejected("input_unavailable", input=plan["name"], reason="shape_changed",
                               actual=[int(size) for size in data_full.shape])
            x_unit = str(context.get("x_unit") or "").strip()
            y_unit = str(context.get("y_unit") or "").strip()
            x_label = str(context.get("xlabel") or "")
            y_label = str(context.get("ylabel") or "")
            x_role, y_role = "X", "Y"
        else:
            raise Rejected("input_unavailable", input=plan["name"], reason="unsupported_page_kind")
        sx = slices.get(0, (0, x.size - 1))
        sy = slices.get(1, (0, y.size - 1))
        x_final = x[sx[0]:sx[1] + 1].copy()
        y_final = y[sy[0]:sy[1] + 1].copy()
        data = data_full[sx[0]:sx[1] + 1, sy[0]:sy[1] + 1]
        x_range = [x_start + sx[0], x_start + sx[1]]
        y_range = [y_start + sy[0], y_start + sy[1]]
        axes = [
            _make_axis(x_role, x_final, x_unit, x_label, index_range=x_range,
                       indices=np.arange(x_range[0], x_range[1] + 1, dtype=np.int64)),
            _make_axis(y_role, y_final, y_unit, y_label, index_range=y_range,
                       indices=np.arange(y_range[0], y_range[1] + 1, dtype=np.int64)),
        ]
        for position, values in ((0, x_final), (1, y_final)):
            planned = plan["axes"][position]
            if planned["size"] == values.size and np.array_equal(planned["values"], values):
                axes[position]["index_range"] = [int(planned["index_range"][0]),
                                                 int(planned["index_range"][1])]
                axes[position]["indices"] = np.array(planned["indices"], dtype=np.int64, copy=True)
    else:
        raise Rejected("input_unavailable", input=plan["name"], reason="unsupported_page_kind")
    data = np.ascontiguousarray(data, dtype=np.float64)
    if tuple(data.shape) != tuple(plan["shape"]):
        raise Rejected("input_unavailable", input=plan["name"], reason="shape_changed",
                       expected=list(plan["shape"]), actual=[int(size) for size in data.shape])
    return {"data": data,
            "axes": axes,
            "labels": labels if kind == "curves" else None}


def _context_unit(context, params, core, key, *, plugin=False, fallback=""):
    lookup = "delay" if str(key) in ("delay", "T") else str(key)
    for source in (context.get("source_coord_units"), params.get("source_coord_units")):
        if isinstance(source, dict):
            value = source.get(key)
            if value is None:
                value = source.get(lookup)
            if isinstance(value, str) and value.strip():
                return value.strip()
    if not plugin and core is not None:
        units = getattr(core, "coord_units", None) or {}
        value = units.get(key)
        if value is None:
            value = units.get(lookup)
        if value is not None and str(value).strip():
            return str(value).strip()
    return str(fallback or "").strip()


def _load_volume(window, plan):
    loader = plan["loader"]
    name = plan["name"]
    try:
        from bandscope.app.volume_source import authorized_volume
        source = authorized_volume(window, plan["source_id"], loader.get("ranges"))
    except Rejected as exc:
        code = str(exc.code)
        if code in ("source_not_found", "source_unavailable"):
            raise Rejected("input_unavailable", input=name, reason=code) from None
        details = dict(exc.details)
        details.setdefault("input", name)
        raise Rejected(code, **details) from None
    except Exception:
        raise Rejected("input_unavailable", input=name, reason="source_unavailable") from None
    selected = source
    reference = None
    if plan["kind"] == "volume4d":
        try:
            from bandscope.app.agent_volume import select_frames
            selected, reference = select_frames(source, loader.get("frames"), loader.get("reference"))
        except Rejected as exc:
            details = dict(exc.details)
            details.setdefault("input", name)
            raise Rejected(exc.code, **details) from None
    data = np.asarray(selected["data"], dtype=np.float64)
    if tuple(data.shape) != tuple(plan["shape"]):
        raise Rejected("input_unavailable", input=name, reason="shape_changed",
                       expected=list(plan["shape"]), actual=[int(size) for size in data.shape])
    for loaded_axis, plan_axis in zip(selected["axes"], plan["axes"]):
        if not np.array_equal(np.asarray(loaded_axis["values"], dtype=np.float64),
                              np.asarray(plan_axis["values"], dtype=np.float64)):
            raise Rejected("stale_revision", input=name, field="revision",
                           current_revision=_digest_value({
                               "kind": "source", "source_id": plan["source_id"],
                               "axes": [_axis_digest(axis) for axis in plan["axes"]]}),
                           next_action="来源坐标已变化，请重新读取后再计算。")
    result = {"data": np.ascontiguousarray(data, dtype=np.float64),
              "axes": [dict(axis) for axis in plan["axes"]], "labels": None}
    if plan["reference_axes"] is not None:
        ref_axes = [dict(axis) for axis in plan["reference_axes"]]
        ref_data = np.asarray(reference["data"], dtype=np.float64)
        if tuple(ref_data.shape) != tuple(plan["reference_shape"]):
            raise Rejected("input_unavailable", input=name, reason="shape_changed",
                           field="reference")
        if not np.array_equal(np.asarray(reference["values"], dtype=np.float64),
                              np.asarray(plan["reference_axes"][-1]["values"], dtype=np.float64)):
            raise Rejected("stale_revision", input=name, field="revision",
                           current_revision=_digest_value({
                               "kind": "source", "source_id": plan["source_id"],
                               "axes": [_axis_digest(axis) for axis in plan["axes"]]}),
                           next_action="参考帧坐标已变化，请重新读取后再计算。")
        indices = np.asarray(plan["reference_indices"], dtype=np.int64)
        result["reference"] = {
            "data": np.ascontiguousarray(ref_data, dtype=np.float64),
            "axes": ref_axes,
            "indices": indices,
        }
    return result


def _load_inputs(window, plans):
    loaded = []
    for plan in plans:
        loader_type = plan["loader"]["type"]
        if loader_type == "page":
            payload = _load_page(window, plan)
        elif loader_type == "measurement":
            payload = _load_measurement(plan)
        else:
            payload = _load_volume(window, plan)
        item = dict(plan)
        item.update(payload)
        item.pop("loader", None)
        loaded.append(item)
    return loaded


# ---------------------------------------------------------------------------
# Output resolution and validation
# ---------------------------------------------------------------------------
def _is_arbitrary_unit(unit):
    return str(unit or "").strip().lower() in ARBITRARY_UNITS


def _resolve_outputs(outputs, inputs):
    by_role = {}
    for item in inputs:
        for axis in item["axes"]:
            by_role.setdefault(axis["role"], []).append((item, axis))
    resolved = []
    for output in outputs:
        chosen_axes = []
        for role in output["axes"]:
            matches = by_role.get(role) or []
            if not matches:
                raise Rejected("contract_violation", reason="unknown_axis", output=output["name"],
                               axis=role, available=sorted(by_role),
                               next_action="输出 axes 必须引用某个输入的轴角色。")
            sizes = {int(axis["size"]) for _item, axis in matches}
            if len(sizes) > 1:
                raise Rejected("contract_violation", reason="ambiguous_axis",
                               output=output["name"], axis=role, sizes=sorted(sizes))
            source_item, axis = matches[0]
            for other_item, other_axis in matches[1:]:
                if not np.array_equal(np.asarray(axis["values"], dtype=np.float64),
                                      np.asarray(other_axis["values"], dtype=np.float64)):
                    raise Rejected("contract_violation", reason="ambiguous_axis",
                                   output=output["name"], axis=role,
                                   reason_detail="coordinates_differ")
            values = np.asarray(axis["values"], dtype=np.float64)
            if values.size > 1:
                steps = np.diff(values)
                if not (np.all(steps > 0) or np.all(steps < 0)):
                    raise Rejected("contract_violation", reason="coordinate_nonmonotonic",
                                   output=output["name"], axis=role)
            chosen_axes.append({
                "role": role, "values": values.copy(), "unit": str(axis["unit"] or ""),
                "label": str(axis["label"] or ""), "size": int(axis["size"]),
                "index_range": [int(axis["index_range"][0]), int(axis["index_range"][1])],
                "direction": axis["direction"], "input": source_item["name"],
                "source_id": source_item["source_id"],
            })
        if not _is_arbitrary_unit(output["unit"]):
            for axis in chosen_axes:
                if not axis["unit"]:
                    raise Rejected("unit_unknown", reason="axis_unit_missing",
                                   output=output["name"], axis=axis["role"],
                                   input=axis["input"],
                                   next_action="该轴缺少单位元数据，不能据此输出带物理单位的结果；"
                                               "请改用无单位/任意单位输出，或为数据源补充单位。")
        kind = output["kind"]
        if kind == "curve":
            shape = (chosen_axes[0]["size"],)
        elif kind == "curves":
            shape = (None, chosen_axes[0]["size"])
        else:
            shape = tuple(axis["size"] for axis in chosen_axes)
        item = dict(output)
        item["resolved_axes"] = chosen_axes
        item["expected_shape"] = shape
        item["origin_source_id"] = chosen_axes[0]["source_id"]
        resolved.append(item)
    return resolved


# ---------------------------------------------------------------------------
# Child I/O and restricted execution
# ---------------------------------------------------------------------------
def _axis_request(axes):
    return [{"role": axis["role"], "label": axis["label"], "unit": axis["unit"],
             "size": int(axis["size"]), "index_range": [int(axis["index_range"][0]),
                                                        int(axis["index_range"][1])],
             "direction": axis["direction"]}
            for axis in axes]


def _build_process_arrays(inputs, outputs, params):
    arrays = {}
    request_inputs = []
    for index, item in enumerate(inputs):
        spec = {"index": index, "name": item["name"], "kind": item["kind"],
                "axes": _axis_request(item["axes"]), "labels": item.get("labels")}
        arrays[f"{index}_data"] = np.ascontiguousarray(item["data"], dtype=np.float64)
        for position, axis in enumerate(item["axes"]):
            arrays[f"{index}_a{position}"] = np.ascontiguousarray(axis["values"], dtype=np.float64)
            arrays[f"{index}_i{position}"] = np.ascontiguousarray(axis["indices"], dtype=np.int64)
        reference = item.get("reference")
        if reference is not None:
            spec["has_reference"] = True
            spec["reference_axes"] = _axis_request(reference["axes"])
            arrays[f"{index}_ref"] = np.ascontiguousarray(reference["data"], dtype=np.float64)
            for position, axis in enumerate(reference["axes"]):
                arrays[f"{index}_ref_a{position}"] = np.ascontiguousarray(
                    axis["values"], dtype=np.float64)
                arrays[f"{index}_ref_i{position}"] = np.ascontiguousarray(
                    axis["indices"], dtype=np.int64)
            arrays[f"{index}_ref_indices"] = np.ascontiguousarray(
                reference.get("indices", []), dtype=np.int64)
        request_inputs.append(spec)
    request_outputs = [{
        "index": item["index"], "name": item["name"], "field": f"out_{item['index']}",
        "kind": item["kind"],
        "shape": [None if size is None else int(size) for size in item["expected_shape"]],
        "unit": item["unit"], "max_curves": MAX_CURVES,
    } for item in outputs]
    request = {"params": params, "inputs": request_inputs, "outputs": request_outputs,
               "max_bytes": MAX_OUTPUT_BYTES, "blocked_events": sorted(BLOCKED_AUDIT_EVENTS)}
    return arrays, request


def _child_failure(work, exit_code, phase):
    contract = None
    error = None
    try:
        contract = json.loads((Path(work) / "contract.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        contract = None
    try:
        error = json.loads((Path(work) / "error.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        error = None
    if isinstance(contract, dict) and isinstance(contract.get("reason"), str):
        details = {"phase": phase, "reason": _clamp_text(contract["reason"], 64)}
        for key, value in contract.items():
            if key == "reason":
                continue
            if isinstance(value, (bool, int, float)) or value is None:
                details[_clamp_text(key, 32)] = value
            elif isinstance(value, str):
                details[_clamp_text(key, 32)] = _clamp_text(value, 200)
            elif isinstance(value, list):
                details[_clamp_text(key, 32)] = value[:16]
        raise Rejected("contract_violation", **details)
    if isinstance(error, dict):
        kind = _clamp_text(error.get("type", "Exception"), 64)
        message = _clamp_text(error.get("message", ""), 300)
        memory = bool(error.get("memory")) or kind.endswith("MemoryError") \
            or "Unable to allocate" in message or "out of memory" in message.lower()
        if memory:
            raise Rejected("memory_exceeded", phase=phase, limit_bytes=int(sandbox.PROCESS_MEMORY),
                           exception=kind, next_action="缩小输入范围或减少中间数组后重试。")
        raise Rejected("invalid_code", phase=phase, reason="exception", exception=kind,
                       message=message, next_action="修正代码中的运行时错误后重新提交。")
    unsigned = int(exit_code) & 0xFFFFFFFF
    if unsigned == 0xC0000017:
        raise Rejected("memory_exceeded", phase=phase, limit_bytes=int(sandbox.PROCESS_MEMORY),
                       next_action="缩小输入范围或减少中间数组后重试。")
    raise Rejected("invalid_code", phase=phase, reason="crashed", exit_code=int(unsigned))


def _map_output_rejection(exc, outputs, phase):
    mapping = {
        "worker_output_missing": "missing_output_file",
        "worker_output_too_large": "output_too_large",
        "worker_output_unreadable": "unreadable_output",
        "worker_output_executable_payload": "executable_payload",
        "worker_output_bad_dtype": "bad_dtype",
        "worker_output_bad_shape": "shape_mismatch",
        "worker_output_undeclared_field": "unexpected_output",
        "worker_output_missing_field": "missing_output",
        "worker_output_nonfinite": "nonfinite",
        "worker_output_nonmonotonic": "nonmonotonic",
        "worker_output_bad_unit": "unit_mismatch",
        "worker_output_bad_meta": "bad_meta",
    }
    reason = mapping.get(str(exc.code), "unreadable_output")
    details = dict(exc.details)
    field = details.pop("field", None)
    output_name = None
    expected = None
    if isinstance(field, str) and field.startswith("out_"):
        try:
            index = int(field[4:])
            item = next((entry for entry in outputs if entry["index"] == index), None)
        except ValueError:
            item = None
        if item is not None:
            output_name = item["name"]
            expected = [None if size is None else int(size) for size in item["expected_shape"]]
    payload = {"phase": phase, "reason": reason}
    if output_name is not None:
        payload["output"] = output_name
    if expected is not None and reason in ("shape_mismatch", "missing_output"):
        payload["expected_shape"] = expected
    for key in ("bytes", "limit", "count"):
        if key in details and isinstance(details[key], (int, float)):
            payload[key] = details[key]
    return Rejected("contract_violation", **payload)


def _read_outputs(path, outputs, phase):
    fields = []
    for item in outputs:
        shape = tuple(item["expected_shape"])
        fields.append(FieldSpec(f"out_{item['index']}", shape, dtype="float64",
                                unit=item["unit"] or None, allow_nan=False))
    spec = ResultSpec(fields=tuple(fields), max_bytes=MAX_OUTPUT_BYTES)
    try:
        read_result(path, spec)
    except Rejected as exc:
        raise _map_output_rejection(exc, outputs, phase) from None
    try:
        with np.load(str(path), allow_pickle=False) as archive:
            arrays = {item["index"]: np.array(archive[f"out_{item['index']}"], dtype=np.float64)
                      for item in outputs}
    except Exception:
        raise Rejected("contract_violation", phase=phase, reason="unreadable_output") from None
    for item in outputs:
        array = arrays[item["index"]]
        if item["kind"] == "curves" and not (1 <= int(array.shape[0]) <= MAX_CURVES):
            raise Rejected("contract_violation", phase=phase, reason="shape_mismatch",
                           output=item["name"], expected=f"1..{MAX_CURVES} curves",
                           actual_shape=[int(size) for size in array.shape])
    return arrays


def _execute_phase(runner, *, phase, code, inputs, outputs, params, timeout, cancelled):
    arrays, request = _build_process_arrays(inputs, outputs, params)
    total_bytes = sum(int(array.nbytes) for array in arrays.values())
    if total_bytes > MAX_INPUT_BYTES:
        raise Rejected("input_too_large", phase=phase, bytes=int(total_bytes),
                       limit=int(MAX_INPUT_BYTES),
                       next_action="缩小 ranges/frames 或改用更小的输入范围。")
    with runner.workdir() as work:
        work_path = Path(work)
        (work_path / "code.py").write_text(code, encoding="utf-8")
        (work_path / "request.json").write_text(json.dumps(request, ensure_ascii=False),
                                                encoding="utf-8")
        np.savez(str(work_path / "input.npz"), **arrays)
        handle = runner.start(work_path, timeout)
        result = runner.wait(handle, cancelled)
        if runner.stopped() or _is_cancelled(cancelled):
            raise _Cancelled(phase)
        state = str(result.get("state") or "exited")
        if state == "terminated":
            raise Rejected("timeout", phase=phase, seconds=round(float(timeout), 3),
                           next_action="缩小输入范围或简化计算后重试。")
        exit_code = int(result.get("exit_code", 1))
        if exit_code != 0:
            raise _child_failure(work_path, exit_code, phase)
        arrays_out = _read_outputs(work_path / "result.npz", outputs, phase)
        if _is_cancelled(cancelled):
            raise _Cancelled(phase)
        return arrays_out


# ---------------------------------------------------------------------------
# Receipt helpers
# ---------------------------------------------------------------------------
def _sample_positions(shape):
    size = int(math.prod(shape)) if shape else 0
    if size <= 0:
        return []
    flat_positions = sorted({0, size // 2, size - 1})
    positions = []
    for flat in flat_positions:
        index = list(np.unravel_index(flat, shape))
        positions.append([int(part) for part in index])
    return positions


def _numeric_summary(array):
    data = np.asarray(array, dtype=np.float64)
    finite = int(np.count_nonzero(np.isfinite(data)))
    total = int(data.size)
    summary = {"shape": [int(size) for size in data.shape], "dtype": "float64",
               "finite": finite, "total": total}
    if total:
        summary.update({"min": float(np.min(data)), "max": float(np.max(data)),
                        "mean": float(np.mean(data))})
        samples = []
        for index in _sample_positions(data.shape):
            samples.append({"index": index, "value": float(data[tuple(index)])})
        summary["samples"] = samples
    else:
        summary.update({"min": None, "max": None, "mean": None, "samples": []})
    return summary


def _input_summary(item):
    axes = [_axis_summary(axis) for axis in item["axes"]]
    summary = {
        "name": item["name"], "kind": item["kind"], "source_id": item["source_id"],
        "page_id": item.get("page_id") or "", "result_id": item.get("result_id") or "",
        "revision": item.get("revision") or "",
        "shape": [int(size) for size in item.get("shape") or ()],
        "axes": axes,
        "ranges": {role: [int(bounds[0]), int(bounds[1])]
                   for role, bounds in (item.get("ranges") or {}).items()},
        "frames": ([int(value) for value in item["frames"]]
                   if item.get("frames") is not None else None),
        "reference": ([int(value) for value in item["reference_indices"]]
                      if item.get("reference_indices") is not None else None),
    }
    if item.get("labels") is not None:
        summary["labels"] = [str(label) for label in item["labels"]]
    reference = item.get("reference")
    if isinstance(reference, dict):
        summary["reference_shape"] = [int(size) for size in reference["data"].shape]
    elif item.get("reference_shape") is not None:
        summary["reference_shape"] = [int(size) for size in item.get("reference_shape") or ()]
    return summary


def _output_axes_summary(output):
    return [_axis_summary({"role": axis["role"], "label": axis["label"], "unit": axis["unit"],
                           "size": axis["size"], "direction": axis["direction"],
                           "index_range": axis["index_range"]})
            for axis in output["resolved_axes"]]


def _cancel_task(cancelled):
    class _Task:
        def check(self):
            if _is_cancelled(cancelled):
                raise _Cancelled("save")

        def advance(self, progress, note=""):
            if _is_cancelled(cancelled):
                raise _Cancelled("save")

    return _Task()


# ---------------------------------------------------------------------------
# Staged public entry points (UI-thread prepare/finish, background phases)
# ---------------------------------------------------------------------------
@dataclass
class PreparedRun:
    """One declared one-off computation split into UI-thread and background phases.

    prepare_run (GUI) -> run_synthetic (background) -> load_real_inputs (GUI) ->
    run_real (background) -> finish_run (GUI).  Background phases only use the
    verified plan fields and never touch window or Qt.
    """
    window: object = field(repr=False)
    directory: object
    clean: dict
    code_info: dict
    outputs: list
    plans: list
    planned_outputs: list
    timeout: float
    request_id: str
    synthetic: list
    synthetic_outputs: list
    started_at: float
    executed: bool = False
    saved_files: list = field(default_factory=list)
    runner: object = None
    root: object = None
    loaded: object = None
    real_outputs: object = None
    arrays: object = None
    closed: bool = False


def _failure_from_exception(request_id, executed, saved_files, exc) -> dict:
    details = dict(exc.details)
    code = str(exc.code)
    next_action = details.pop("next_action", "")
    receipt = _failure(code, request_id=request_id, executed=executed, **details)
    if saved_files and "saved" not in receipt:
        receipt["saved"] = list(saved_files)
    if next_action:
        receipt["next_action"] = next_action
    return receipt


def _operation_failed_receipt(request_id, executed, saved_files, exc) -> dict:
    receipt = _failure("operation_failed", request_id=request_id, executed=executed,
                       reason=type(exc).__name__,
                       next_action="一次性计算未完成；没有改写成普通进程，请检查输入后重试。")
    if saved_files:
        receipt["saved"] = list(saved_files)
    return receipt


def _cancelled_receipt(request_id, executed, saved_files, phase) -> dict:
    return _failure("cancelled", request_id=request_id, executed=executed, phase=phase,
                    saved=list(saved_files),
                    next_action="已取消并清理临时文件，可重新发起该计算。")


def abort_run(stage) -> None:
    """Close the restricted runner and remove the temporary root (idempotent)."""
    if stage is None:
        return
    runner, stage.runner = stage.runner, None
    if runner is not None:
        try:
            runner.close()
        except Exception:
            pass
    root, stage.root = stage.root, None
    if root is not None:
        _remove_tree(root)
    stage.closed = True


def prepare_run(window, args, *, sources, directory, cancelled=None, progress=None):
    """界面线程：校验、核对来源/输出并构建合成输入；返回 (提前回执, PreparedRun)。"""
    request_id = ""
    started_at = time.monotonic()
    if isinstance(args, dict) and isinstance(args.get("request_id"), str):
        request_id = args["request_id"]
    try:
        clean = _validate_args(args)
        request_id = clean["request_id"]
        code_info = _validate_code(clean["code"])
        raw_inputs = _validate_input_struct(clean["inputs"])
        outputs = _validate_output_declarations(clean["outputs"])
        if sources is None:
            authorized = frozenset()
        elif isinstance(sources, dict):
            authorized = frozenset(str(key) for key in sources)
        else:
            authorized = frozenset(str(value) for value in sources)
        plans = _plan_inputs(window, raw_inputs, authorized)
        planned_outputs = _resolve_outputs(outputs, plans)
        timeout = float(DEFAULT_TIMEOUT)
        if any(output["kind"] in VOLUME_KINDS for output in planned_outputs):
            if directory is None or not Path(directory).is_dir():
                raise Rejected("invalid_directory", field="directory",
                               next_action="请先在窗口中选择一个存在的导出目录。")
            for output in planned_outputs:
                if output["kind"] not in VOLUME_KINDS:
                    continue
                target = Path(directory) / output["filename"]
                if target.exists():
                    raise Rejected("exists", output=output["name"], filename=output["filename"],
                                   next_action="目标文件已存在，不会覆盖；请换一个文件名。")
        status = isolation_status()
        if not status.get("ok"):
            return _isolation_failure(request_id, status.get("reason"),
                                      status.get("detail", "")), None
        if _is_cancelled(cancelled):
            return _cancelled_receipt(request_id, False, [], "planning"), None
        synthetic = []
        for plan in plans:
            item = dict(plan)
            item["data"] = _synthetic_array(plan["shape"])
            item["axes"] = _synthetic_axes(plan["axes"])
            if plan.get("reference_shape") is not None:
                item["reference"] = {
                    "data": _synthetic_array(plan["reference_shape"]),
                    "axes": _synthetic_axes(plan["reference_axes"]),
                    "indices": np.asarray(plan["reference_axes"][-1]["indices"], dtype=np.int64),
                }
            synthetic.append(item)
        synthetic_outputs = _resolve_outputs(outputs, synthetic)
        stage = PreparedRun(
            window=window, directory=directory, clean=clean, code_info=code_info,
            outputs=outputs, plans=plans, planned_outputs=planned_outputs,
            timeout=timeout, request_id=request_id, synthetic=synthetic,
            synthetic_outputs=synthetic_outputs, started_at=started_at,
        )
        _report_progress(progress, 0.05, "已核对输入")
        return None, stage
    except _Cancelled as exc:
        return _cancelled_receipt(request_id, False, [], exc.phase), None
    except Rejected as exc:
        return _failure_from_exception(request_id, False, [], exc), None
    except Exception as exc:
        return _operation_failed_receipt(request_id, False, [], exc), None


def run_synthetic(stage: PreparedRun, *, cancel_token=None, progress=None):
    """后台线程：在受限进程中用合成输入验证提交代码的契约。"""
    if stage.closed:
        return _cancelled_receipt(stage.request_id, stage.executed, stage.saved_files, "synthetic")
    try:
        stage.root = Path(tempfile.mkdtemp(prefix=WORK_PREFIX))
        stage.runner = _make_runner(stage.root, stage.timeout)
        _report_progress(progress, 0.1, "合成契约检查")
        _execute_phase(stage.runner, phase="synthetic", code=stage.clean["code"],
                       inputs=stage.synthetic, outputs=stage.synthetic_outputs,
                       params=stage.clean["params"], timeout=stage.timeout,
                       cancelled=cancel_token)
        _report_progress(progress, 0.4, "合成契约检查通过")
    except _Cancelled as exc:
        abort_run(stage)
        return _cancelled_receipt(stage.request_id, stage.executed, stage.saved_files, exc.phase)
    except Rejected as exc:
        abort_run(stage)
        if str(exc.code) == "isolation_unavailable":
            return _isolation_failure(stage.request_id, exc.details.get("reason", "launch_failed"),
                                      "restricted process could not be started")
        return _failure_from_exception(stage.request_id, stage.executed, stage.saved_files, exc)
    except OSError as error:
        abort_run(stage)
        return _isolation_failure(stage.request_id, "launch_failed", type(error).__name__)
    except Exception as exc:
        abort_run(stage)
        return _operation_failed_receipt(stage.request_id, stage.executed,
                                         stage.saved_files, exc)
    if _is_cancelled(cancel_token):
        abort_run(stage)
        return _cancelled_receipt(stage.request_id, stage.executed, stage.saved_files, "synthetic")
    return None


def load_real_inputs(stage: PreparedRun, window=None, *, cancel_token=None, progress=None):
    """界面线程：合成契约通过后短时间读取已授权输入快照。"""
    if stage.closed:
        return _cancelled_receipt(stage.request_id, stage.executed, stage.saved_files, "loading")
    if _is_cancelled(cancel_token):
        abort_run(stage)
        return _cancelled_receipt(stage.request_id, stage.executed, stage.saved_files, "synthetic")
    target_window = stage.window if window is None else window
    try:
        loaded = _load_inputs(target_window, stage.plans)
        real_outputs = _resolve_outputs(stage.outputs, loaded)
        if any(item["expected_shape"] != planned["expected_shape"]
               for item, planned in zip(real_outputs, stage.planned_outputs)):
            raise Rejected("input_unavailable", reason="shape_changed",
                           next_action="输入形状已变化，请重新核对后再提交。")
    except _Cancelled as exc:
        abort_run(stage)
        return _cancelled_receipt(stage.request_id, stage.executed, stage.saved_files, exc.phase)
    except Rejected as exc:
        abort_run(stage)
        return _failure_from_exception(stage.request_id, stage.executed, stage.saved_files, exc)
    except Exception as exc:
        abort_run(stage)
        return _operation_failed_receipt(stage.request_id, stage.executed,
                                         stage.saved_files, exc)
    if _is_cancelled(cancel_token):
        abort_run(stage)
        return _cancelled_receipt(stage.request_id, stage.executed, stage.saved_files, "loading")
    stage.loaded = loaded
    stage.real_outputs = real_outputs
    _report_progress(progress, 0.5, "已读取已核对输入")
    return None


def run_real(stage: PreparedRun, *, cancel_token=None, progress=None):
    """后台线程：用已授权输入在受限进程中执行真实计算。"""
    if stage.closed or stage.loaded is None or stage.real_outputs is None:
        return _failure("input_unavailable", request_id=stage.request_id,
                        executed=stage.executed, reason="missing_inputs")
    stage.executed = True
    try:
        _report_progress(progress, 0.55, "受限进程计算")
        arrays = _execute_phase(stage.runner, phase="real", code=stage.clean["code"],
                                inputs=stage.loaded, outputs=stage.real_outputs,
                                params=stage.clean["params"], timeout=stage.timeout,
                                cancelled=cancel_token)
        _report_progress(progress, 0.9, "受限进程计算完成")
    except _Cancelled as exc:
        abort_run(stage)
        return _cancelled_receipt(stage.request_id, stage.executed, stage.saved_files, exc.phase)
    except Rejected as exc:
        abort_run(stage)
        if str(exc.code) == "isolation_unavailable":
            receipt = _isolation_failure(stage.request_id,
                                         exc.details.get("reason", "launch_failed"),
                                         "restricted process could not be started")
            receipt["executed"] = False
            return receipt
        return _failure_from_exception(stage.request_id, stage.executed, stage.saved_files, exc)
    except OSError as error:
        abort_run(stage)
        receipt = _isolation_failure(stage.request_id, "launch_failed", type(error).__name__)
        receipt["executed"] = False
        return receipt
    except Exception as exc:
        abort_run(stage)
        return _operation_failed_receipt(stage.request_id, stage.executed,
                                         stage.saved_files, exc)
    if _is_cancelled(cancel_token):
        abort_run(stage)
        return _cancelled_receipt(stage.request_id, stage.executed, stage.saved_files, "real")
    stage.arrays = arrays
    return None


def finish_run(stage: PreparedRun, window=None, *, cancel_token=None, progress=None,
               directory=None) -> dict:
    """界面线程：生成结果摘要、确认写回并打开体积文件；始终清理临时资源。"""
    target_window = stage.window if window is None else window
    target_directory = stage.directory if directory is None else directory
    request_id = stage.request_id
    executed = stage.executed
    saved_files = stage.saved_files
    clean = stage.clean
    code_info = stage.code_info
    timeout = stage.timeout
    directory = target_directory
    try:
        if stage.arrays is None or stage.real_outputs is None or stage.loaded is None:
            raise RuntimeError("real phase has not completed")
        arrays = stage.arrays
        real_outputs = stage.real_outputs
        loaded = stage.loaded
        output_receipts = []
        for output in real_outputs:
            array = arrays[output["index"]]
            summary = _numeric_summary(array)
            entry = {
                "name": output["name"], "kind": output["kind"], "unit": output["unit"],
                "shape": [int(size) for size in array.shape],
                "axes": _output_axes_summary(output),
                "summary": summary,
                "saved": None,
            }
            if output["kind"] not in VOLUME_KINDS:
                output_receipts.append(entry)
                continue
            axes_payload = []
            for axis in output["resolved_axes"]:
                axes_payload.append({
                    "role": axis["role"], "values": np.array(axis["values"], dtype=np.float64, copy=True),
                    "unit": axis["unit"], "label": axis["label"],
                })
            volume_kind = "volume_3d" if output["kind"] == "volume3d" else "volume_4d"
            volume_result = {
                "name": output["name"], "kind": volume_kind, "label": output["name"],
                "unit": output["unit"], "data": array,
                "axes": axes_payload, "summary": summary,
            }
            scan_axis = next((axis for axis in output["resolved_axes"] if axis["role"] == "T"), None)
            analysis = {
                "plugin_id": "oneshot", "plugin_version": "", "source_id": output["origin_source_id"],
                "title": f"一次性计算 · {output['name']}",
                "params": {"request_id": request_id, "output": output["name"],
                           "params": clean["params"], "code_sha256": code_info["sha256"]},
                "scan_points": [] if scan_axis is None else [float(value) for value in scan_axis["values"]],
            }
            if _is_cancelled(cancel_token):
                return _cancelled_receipt(request_id, executed, saved_files, "save")
            try:
                committed = volume_results.commit_volume(
                    volume_result, directory=directory, filename=output["filename"],
                    analysis=analysis, task=_cancel_task(cancel_token))
            except _Cancelled:
                return _cancelled_receipt(request_id, executed, saved_files, "save")
            except Rejected as exc:
                details = dict(exc.details)
                details.pop("path", None)
                details.pop("directory", None)
                details["output"] = output["name"]
                details["saved"] = list(saved_files)
                raise Rejected(exc.code, **details) from None
            if _is_cancelled(cancel_token):
                try:
                    Path(committed["path"]).unlink()
                except OSError:
                    pass
                return _cancelled_receipt(request_id, executed, saved_files, "save")
            try:
                opened = volume_results.open_volume(target_window, committed["path"], committed["saved"])
            except Rejected as exc:
                details = dict(exc.details)
                details.pop("path", None)
                details["output"] = output["name"]
                details["filename"] = output["filename"]
                details["file_written"] = output["filename"]
                details["saved"] = list(saved_files)
                raise Rejected(exc.code, **details) from None
            saved_entry = {
                "output": output["name"], "kind": output["kind"], "unit": output["unit"],
                "filename": output["filename"],
                "bytes": int(Path(committed["path"]).stat().st_size),
                "source_id": opened["source_id"], "page_id": opened["page_id"],
                "reopened": opened["reopened"],
            }
            saved_files.append(saved_entry)
            entry["saved"] = saved_entry
            output_receipts.append(entry)
        receipt = {
            "ok": True, "request_id": request_id, "executed": True,
            "elapsed_seconds": round(time.monotonic() - stage.started_at, 3),
            "method": {"entry": "compute", "signature": "compute(inputs, params) -> dict",
                       "dependencies": list(ALLOWED_IMPORTS), "code_chars": code_info["chars"],
                       "code_sha256": code_info["sha256"]},
            "params": clean["params"],
            "inputs": {item["name"]: _input_summary(item) for item in loaded},
            "outputs": output_receipts,
            "saved": list(saved_files),
            "criteria": {"finite_values": True, "strictly_monotonic_output_axes": True,
                         "synthetic_contract": True, "max_input_bytes": MAX_INPUT_BYTES,
                         "max_output_bytes": MAX_OUTPUT_BYTES, "timeout_seconds": timeout},
            "validation": {
                "synthetic": {"passed": True,
                              "checked": ["entry", "mapping", "output_names", "dtype", "shape",
                                          "finite", "no_io"]},
                "host": {"passed": True,
                         "checked": ["kind", "dimensionality", "axis_lengths",
                                     "coordinates_monotonic", "unit_text", "finite", "size"],
                         "readback": bool(saved_files),
                         "reopened_pointwise": bool(saved_files)},
                "isolation": {"verified": True, "launcher": "AppContainer",
                              "memory_limit_bytes": int(sandbox.PROCESS_MEMORY),
                              "process_limit": 1, "timeout_seconds": timeout},
            },
            "check_basis": {
                "synthetic": "code ran on shape-derived synthetic arrays before any authorised read",
                "outputs": "validated through worker_output and host axis/unit/shape checks",
                "volume_files": ("host re-read each committed NPZ and compared every point after "
                                 "reopening the source") if saved_files else None,
            },
        }
        _report_progress(progress, 1.0, "完成")
        return receipt
    except _Cancelled as exc:
        return _cancelled_receipt(request_id, executed, saved_files, exc.phase)
    except Rejected as exc:
        return _failure_from_exception(request_id, executed, saved_files, exc)
    except Exception as exc:
        return _operation_failed_receipt(request_id, executed, saved_files, exc)
    finally:
        abort_run(stage)


def run(window, args, *, sources, directory, cancelled=None, progress=None) -> dict:
    """Execute one declared one-off computation; return a JSON-safe receipt.

    Synchronous compatibility wrapper over the staged entry points above; it runs
    every phase in the calling thread.  ``cancelled`` accepts a callable, a
    CancelToken or a threading.Event; ``progress`` is progress(fraction, message).
    """
    receipt, stage = prepare_run(window, args, sources=sources, directory=directory,
                                 cancelled=cancelled, progress=progress)
    if receipt is not None:
        return receipt
    try:
        receipt = run_synthetic(stage, cancel_token=cancelled, progress=progress)
        if receipt is not None:
            return receipt
        receipt = load_real_inputs(stage, window, cancel_token=cancelled, progress=progress)
        if receipt is not None:
            return receipt
        receipt = run_real(stage, cancel_token=cancelled, progress=progress)
        if receipt is not None:
            return receipt
        return finish_run(stage, window, cancel_token=cancelled, progress=progress)
    finally:
        abort_run(stage)

