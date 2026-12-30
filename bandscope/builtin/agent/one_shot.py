# -*- coding: utf-8 -*-
"""受限一次性数值计算：AppContainer + Job Object 子进程，隔离不可用绝不降级。

宿主只接受声明过的输入/输出结构；子进程里运行的 `compute(inputs, params)`
只允许导入 numpy，经审计钩子阻止文件、进程、网络与动态执行；结果文件由
`worker_output.read_result` 以允许清单校验后才回到宿主。
"""
from __future__ import annotations

import ast
import json
import math
import os
import re
import shutil
import tempfile
import time
from pathlib import Path
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence, Tuple

import numpy as np

from . import sandbox
from .tools import Rejected
from .worker_output import FieldSpec, ResultSpec, read_result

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
AXES_COUNT = {"curve": 1, "curves": 1, "map2d": 2, "volume3d": 3, "volume4d": 4}
ALLOWED_IMPORTS = ("numpy",)
NAME_PATTERN = re.compile(r"[a-z][a-z0-9_]{0,31}")
FILENAME_PATTERN = re.compile(r"[\w-][\w -]{0,95}\.npz")

OUTPUT_KEYS = frozenset({"name", "kind", "unit", "axes", "filename"})
INPUT_KEYS = frozenset({"name", "kind", "source_id", "page_id", "result_id", "revision",
                        "ranges", "frames", "reference"})
ARG_KEYS = frozenset({"request_id", "inputs", "code", "params", "outputs"})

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


def _clamp_text(value: Any, limit: int = 300) -> str:
    text = "".join(ch for ch in str(value or "") if ch.isprintable())
    return text[:limit]


def _sha256_text(text: str) -> str:
    import hashlib

    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def isolation_status() -> Dict[str, Any]:
    """Whether the restricted launcher can be used on this machine and why."""
    if not sandbox.available():
        return {"ok": False, "reason": "platform_not_supported",
                "detail": "受限数值运行需要 Windows AppContainer，当前平台不可用。",
                "alternatives": [dict(item) for item in ISOLATION_ALTERNATIVES]}
    return {"ok": True, "reason": "", "detail": "", "alternatives": []}


def _isolation_failure(request_id: str, reason: str, detail: str) -> Dict[str, Any]:
    return {
        "ok": False,
        "error_code": "isolation_unavailable",
        "request_id": request_id,
        "executed": False,
        "reason": str(reason or "verification_missing"),
        "detail": str(detail or ""),
        "alternatives": [dict(item) for item in ISOLATION_ALTERNATIVES],
        "next_action": "当前环境的受限数值运行不可用或未通过验证，不会改用普通 Python 进程；"
                       "可以切到插件制作、改用已有工具，或自己填写做法。",
    }


def _validate_code(code: Any) -> Dict[str, Any]:
    if not isinstance(code, str) or not 1 <= len(code) <= MAX_CODE_CHARS:
        raise Rejected("invalid_code", reason="length", min_chars=1, max_chars=MAX_CODE_CHARS)
    if "\x00" in code:
        raise Rejected("invalid_code", reason="length", detail="null byte")
    try:
        tree = ast.parse(code, mode="exec")
    except SyntaxError as error:
        raise Rejected("invalid_code", reason="syntax_error", line=int(error.lineno or 0),
                       column=int(error.offset or 0), message=_clamp_text(error.msg, 120)) from None
    entry = None
    for node in tree.body:
        if isinstance(node, ast.AsyncFunctionDef) and node.name == "compute":
            raise Rejected("invalid_code", reason="bad_signature", expected="def compute(inputs, params):")
        if isinstance(node, ast.FunctionDef) and node.name == "compute" and entry is None:
            entry = node
    if entry is None:
        raise Rejected("invalid_code", reason="missing_entry",
                       expected="def compute(inputs, params):",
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
                                   allowed=list(ALLOWED_IMPORTS))
        elif isinstance(node, ast.ImportFrom):
            root = str(node.module or "").split(".")[0] if not node.level else ""
            if root not in ALLOWED_IMPORTS:
                raise Rejected("invalid_code", reason="disallowed_import",
                               module=_clamp_text(node.module or ".", 64), line=int(node.lineno),
                               allowed=list(ALLOWED_IMPORTS))
        elif isinstance(node, ast.Name):
            if node.id in FORBIDDEN_NAMES:
                raise Rejected("invalid_code", reason="forbidden_name", name=node.id, line=int(node.lineno))
        elif isinstance(node, ast.Call):
            target = node.func
            if isinstance(target, ast.Name) and target.id in FORBIDDEN_CALLS:
                raise Rejected("invalid_code", reason="forbidden_call", name=target.id, line=int(node.lineno))
        elif isinstance(node, ast.Attribute):
            if node.attr in FORBIDDEN_ATTRS:
                raise Rejected("invalid_code", reason="forbidden_attribute", name=node.attr,
                               line=int(node.lineno))
    return {"entry": "compute", "chars": len(code), "sha256": _sha256_text(code)}


def _validate_args(args: Any) -> Dict[str, Any]:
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
        raise Rejected("invalid_arguments", field="inputs", reason="count", min=1, max=MAX_INPUTS)
    outputs = args["outputs"]
    if not isinstance(outputs, list) or not 1 <= len(outputs) <= MAX_OUTPUTS:
        raise Rejected("invalid_arguments", field="outputs", reason="count", min=1, max=MAX_OUTPUTS)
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
        raise Rejected("invalid_arguments", field="params", reason="too_large", limit=MAX_PARAMS_BYTES)
    return {"request_id": request_id, "inputs": inputs, "code": args["code"],
            "params": json.loads(encoded), "outputs": outputs}


def _validate_input_struct(inputs: Sequence[Any]) -> List[Dict[str, Any]]:
    normalized: List[Dict[str, Any]] = []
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
        normalized.append(dict(item))
    return normalized


def _validate_output_declarations(raw_outputs: Sequence[Any], inputs: Sequence[Mapping[str, Any]]) -> List[Dict[str, Any]]:
    normalized: List[Dict[str, Any]] = []
    seen = set()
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
        if name in seen:
            raise Rejected("invalid_arguments", field=f"outputs[{index}].name", reason="duplicate")
        seen.add(name)
        kind = item.get("kind")
        if kind not in KINDS:
            raise Rejected("invalid_arguments", field=f"outputs[{index}].kind", reason="invalid")
        axes = item.get("axes")
        if axes is not None:
            if not isinstance(axes, list) or not 1 <= len(axes) <= 4:
                raise Rejected("invalid_arguments", field=f"outputs[{index}].axes", reason="invalid")
            if len(axes) != AXES_COUNT[kind]:
                raise Rejected("invalid_arguments", field=f"outputs[{index}].axes", reason="invalid_length")
        unit = item.get("unit", "")
        if unit is not None and (not isinstance(unit, str) or len(unit) > 32):
            raise Rejected("invalid_arguments", field=f"outputs[{index}].unit", reason="invalid")
        filename = item.get("filename")
        if filename is not None and (not isinstance(filename, str) or not FILENAME_PATTERN.fullmatch(filename)):
            raise Rejected("invalid_arguments", field=f"outputs[{index}].filename", reason="invalid")
        entry = {"index": index, "name": name, "kind": kind, "unit": str(unit or ""),
                 "axes": list(axes or []), "filename": filename}
        entry["expected_shape"] = (None,) * AXES_COUNT[kind]
        normalized.append(entry)
    return normalized


def _axis_request(axes: Sequence[Mapping[str, Any]]) -> List[Dict[str, Any]]:
    return [{"role": axis.get("role", ""), "label": axis.get("label", ""),
             "unit": axis.get("unit", "")} for axis in axes]


def _build_process_arrays(inputs: Sequence[Mapping[str, Any]], outputs: Sequence[Mapping[str, Any]],
                          params: Mapping[str, Any]) -> Tuple[Dict[str, np.ndarray], Dict[str, Any]]:
    arrays: Dict[str, np.ndarray] = {}
    request_inputs = []
    for index, item in enumerate(inputs):
        spec = {"index": index, "name": item["name"], "kind": item["kind"],
                "axes": _axis_request(item.get("axes") or []), "labels": item.get("labels")}
        arrays[f"{index}_data"] = np.ascontiguousarray(item["data"], dtype=np.float64)
        for position, axis in enumerate(item.get("axes") or []):
            arrays[f"{index}_a{position}"] = np.ascontiguousarray(axis.get("values", []), dtype=np.float64)
            indices = axis.get("indices")
            if indices is None:
                indices = np.arange(len(axis.get("values", [])), dtype=np.int64)
            arrays[f"{index}_i{position}"] = np.ascontiguousarray(indices, dtype=np.int64)
        request_inputs.append(spec)
    request_outputs = [{
        "index": item["index"], "name": item["name"], "field": f"out_{item['index']}",
        "kind": item["kind"],
        "shape": [None if size is None else int(size) for size in item["expected_shape"]],
        "unit": item["unit"], "max_curves": MAX_CURVES,
    } for item in outputs]
    request = {"params": dict(params), "inputs": request_inputs, "outputs": request_outputs,
               "max_bytes": MAX_OUTPUT_BYTES, "blocked_events": sorted(BLOCKED_AUDIT_EVENTS)}
    return arrays, request


def _child_failure(work: Path, exit_code: int) -> None:
    contract = None
    error = None
    try:
        contract = json.loads((work / "contract.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        contract = None
    try:
        error = json.loads((work / "error.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        error = None
    if isinstance(contract, dict) and isinstance(contract.get("reason"), str):
        details = {"reason": _clamp_text(contract["reason"], 64)}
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
            raise Rejected("memory_exceeded", limit_bytes=int(sandbox.PROCESS_MEMORY), exception=kind)
        raise Rejected("invalid_code", reason="exception", exception=kind, message=message)
    unsigned = int(exit_code) & 0xFFFFFFFF
    if unsigned == 0xC0000017:
        raise Rejected("memory_exceeded", limit_bytes=int(sandbox.PROCESS_MEMORY))
    raise Rejected("invalid_code", reason="crashed", exit_code=int(unsigned))


def _read_outputs(path: Path, outputs: Sequence[Mapping[str, Any]]) -> Dict[int, np.ndarray]:
    fields = []
    for item in outputs:
        shape = tuple(item["expected_shape"])
        fields.append(FieldSpec(f"out_{item['index']}", shape, dtype="float64",
                                unit=item["unit"] or None, allow_nan=False))
    spec = ResultSpec(fields=tuple(fields), max_bytes=MAX_OUTPUT_BYTES)
    try:
        read_result(path, spec)
    except Rejected as exc:
        raise Rejected("contract_violation", reason=str(exc.code), **dict(exc.details)) from None
    try:
        with np.load(str(path), allow_pickle=False) as archive:
            arrays = {item["index"]: np.array(archive[f"out_{item['index']}"], dtype=np.float64)
                      for item in outputs}
    except Exception:
        raise Rejected("contract_violation", reason="unreadable_output") from None
    for item in outputs:
        array = arrays[item["index"]]
        if item["kind"] == "curves" and not (1 <= int(array.shape[0]) <= MAX_CURVES):
            raise Rejected("contract_violation", reason="shape_mismatch", output=item["name"])
    return arrays


class _RestrictedRunner:
    """One verified temporary AppContainer + Job Object run."""

    def __init__(self, base: Path, timeout: float) -> None:
        self._base = Path(base)
        self._timeout = float(timeout)
        self._sandbox = None
        self._stopped = False
        self._runtime = None

    def prepare(self) -> None:
        if not sandbox.available():
            raise Rejected("isolation_unavailable", reason="platform_not_supported")
        runtime = sandbox.stage_runtime(self._base / "runtime")
        self._runtime = runtime
        self._sandbox = sandbox.Sandbox(runtime)
        sandbox.grant(self._sandbox.sid, self._base / "runtime", "(OI)(CI)(RX)")

    def execute(self, work: Path, *, code: str, request: Mapping[str, Any],
                arrays: Mapping[str, np.ndarray], cancelled: Optional[Callable[[], bool]] = None) -> Tuple[int, Dict[str, Any]]:
        self.prepare()
        work.mkdir(parents=True, exist_ok=True)
        (work / "code.py").write_text(code, encoding="utf-8")
        (work / "request.json").write_text(json.dumps(request, ensure_ascii=False), encoding="utf-8")
        np.savez(str(work / "input.npz"), **arrays)
        assert self._sandbox is not None
        sandbox.lower_integrity(work)
        sandbox.grant(self._sandbox.sid, work, "(OI)(CI)(M)")
        _pid, handle = self._sandbox.start(CHILD, [str(work)], str(work))
        deadline = time.monotonic() + self._timeout
        result: Dict[str, Any] = {"state": "exited", "exit_code": 1}
        while True:
            if cancelled is not None and cancelled():
                self._sandbox.terminate()
                self._sandbox.wait(handle, 5000, terminate_on_deadline=True)
                result = {"state": "cancelled", "exit_code": 1}
                break
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                result = self._sandbox.wait(handle, 0, terminate_on_deadline=True)
                if result.get("state") != "terminated":
                    try:
                        self._sandbox.terminate()
                    except Exception:
                        pass
                result["state"] = "terminated"
                break
            step = min(200, max(1, int(remaining * 1000)))
            result = self._sandbox.wait(handle, step, terminate_on_deadline=False)
            if result.get("state") != "running":
                break
        return int(result.get("exit_code", 1)), result

    def close(self) -> None:
        box, self._sandbox = self._sandbox, None
        if box is not None:
            try:
                box.close()
            except Exception:
                pass


class FakeRunner:
    """Deterministic in-process protocol double for offline tests only."""

    def __init__(self, *, execute: Optional[Callable[..., Tuple[int, Dict[str, Any]]]] = None) -> None:
        self._execute = execute
        self._stopped = False

    def execute(self, work: Path, *, code: str, request: Mapping[str, Any],
                arrays: Mapping[str, np.ndarray], cancelled: Optional[Callable[[], bool]] = None) -> Tuple[int, Dict[str, Any]]:
        if self._execute is not None:
            return self._execute(work, code=code, request=request, arrays=arrays, cancelled=cancelled)
        work.mkdir(parents=True, exist_ok=True)
        (work / "request.json").write_text(json.dumps(request, ensure_ascii=False), encoding="utf-8")
        outputs = request.get("outputs") or []
        fields = {}
        values = {}
        exec_globals: Dict[str, Any] = {"numpy": np}
        namespace: Dict[str, Any] = {"__name__": "bandscope_oneshot_user"}
        exec(compile(code, "<oneshot>", "exec"), namespace)
        function = namespace.get("compute")
        if not callable(function):
            return 1, {"state": "exited", "exit_code": 1}
        inputs = {}
        for spec in request["inputs"]:
            index = spec["index"]
            data = arrays[f"{index}_data"].copy()
            axes = []
            for pos, meta in enumerate(spec.get("axes") or []):
                axes.append({"role": meta.get("role", ""), "label": meta.get("label", ""),
                             "unit": meta.get("unit", ""),
                             "values": arrays[f"{index}_a{pos}"].copy(),
                             "indices": arrays[f"{index}_i{pos}"].copy()})
            inputs[spec["name"]] = {"kind": spec["kind"], "data": data, "axes": axes}
        returned = function(inputs, dict(request.get("params") or {}))
        if not isinstance(returned, dict):
            return 1, {"state": "exited", "exit_code": 1}
        for item in outputs:
            value = returned.get(item["name"])
            if value is None:
                return 1, {"state": "exited", "exit_code": 32}
            array = np.asarray(value, dtype=np.float64)
            fields[f"out_{item['index']}"] = array
            values[item["name"]] = array
        units = {f"out_{item['index']}": item["unit"] for item in outputs if item.get("unit")}
        np.savez(str(work / "result.npz"), __meta__=np.array(json.dumps({"units": units})), **fields)
        return 0, {"state": "exited", "exit_code": 0}


def expected_rank_for(one_kind: str) -> Optional[int]:
    if one_kind == "curve":
        return 1
    if one_kind == "curves":
        return 1
    if one_kind == "map2d":
        return 2
    if one_kind == "volume3d":
        return 3
    if one_kind == "volume4d":
        return 4
    return None


def select_input(spec: Mapping[str, Any], data: np.ndarray, axes: Sequence[Mapping[str, Any]],
                 mask: Optional[np.ndarray] = None) -> Dict[str, Any]:
    """Slice signal, quality, physical coordinates and original indices together."""
    expected = expected_rank_for(spec["kind"])
    if data.ndim != expected:
        raise Rejected("input_unavailable", name=spec.get("name"), reason="rank_mismatch",
                       expected_rank=expected, actual_rank=int(data.ndim))
    if len(axes) != data.ndim:
        raise Rejected("input_unavailable", reason="missing_axis")
    if "reference" in spec:
        raise Rejected("invalid_arguments", field="reference", reason="unsupported_reference",
                       next_action="请用单独的 volume4d 输入及 frames 指定参考帧。")
    roles = [axis["role"] for axis in axes]
    ranges = spec.get("ranges") or {}
    if set(ranges) - set(roles):
        raise Rejected("invalid_arguments", field="ranges", reason="missing_axis")
    frames = spec.get("frames")
    if frames is not None and (data.ndim != 4 or roles[-1] != "T" or "T" in ranges):
        raise Rejected("invalid_arguments", field="frames", reason="requires_scan_without_time_range")
    selected = []
    for dim, axis in enumerate(axes):
        values = np.asarray(axis["values"], dtype=np.float64)
        if values.ndim != 1 or values.size != data.shape[dim] or not np.all(np.isfinite(values)):
            raise Rejected("input_unavailable", reason="invalid_axis", axis=axis["role"])
        indices = np.arange(values.size, dtype=np.int64)
        if frames is not None and dim == 3:
            if (not frames or any(type(i) is not int or not 0 <= i < values.size for i in frames)
                    or len(set(frames)) != len(frames)):
                raise Rejected("invalid_arguments", field="frames", reason="invalid_frame_indices")
            indices = np.asarray(frames, dtype=np.int64)
        elif axis["role"] in ranges:
            low, high = sorted(ranges[axis["role"]])
            indices = np.flatnonzero((values >= low) & (values <= high))
            if not indices.size:
                raise Rejected("input_unavailable", name=spec.get("name"), reason="empty_range")
        selected.append(dict(axis, values=values[indices], indices=indices))
    # Match _build_process_arrays (float64 data, float64 axes and int64 indices).
    # Do this before slicing, so a narrow final axis never needs a full scan copy.
    sizes = [int(a["indices"].size) for a in selected]
    nbytes = math.prod(sizes) * 8 + sum(sizes) * 16
    if nbytes > MAX_INPUT_BYTES:
        raise Rejected("input_too_large", name=spec.get("name"), bytes=nbytes, limit=MAX_INPUT_BYTES,
                       next_action="请缩小物理范围或分批指定扫描帧。")
    if frames is not None or tuple(sizes) != data.shape:
        index = np.ix_(*(a["indices"] for a in selected))
        data = data[index]
        if mask is not None:
            mask = mask[index]
    result = np.array(data, dtype=np.float64, copy=True)
    if mask is not None:
        result[~mask] = np.nan
    return {"data": result, "axes": selected}


def _numeric_summary(array: np.ndarray) -> Dict[str, Any]:
    data = np.asarray(array, dtype=np.float64)
    summary = {
        "shape": [int(size) for size in data.shape],
        "dtype": data.dtype.name,
        "finite": int(np.count_nonzero(np.isfinite(data))),
        "total": int(data.size),
    }
    if data.size:
        summary["min"] = float(np.min(data))
        summary["max"] = float(np.max(data))
        summary["mean"] = float(np.mean(data))
        if data.size <= 256:
            summary["values"] = data.tolist()
    return summary


def run_oneshot(
    args: Mapping[str, Any],
    *,
    resolve_inputs: Callable[[Mapping[str, Any]], Mapping[str, Any]],
    runner_factory: Optional[Callable[[Path, float], Any]] = None,
    storage: Any = None,
    timeout: float = DEFAULT_TIMEOUT,
    export_dir: Optional[Path] = None,
    cancelled: Optional[Callable[[], bool]] = None,
) -> Dict[str, Any]:
    """Validate and execute one restricted one-shot computation request."""
    try:
        normalized = _validate_args(args)
        code_info = _validate_code(normalized["code"])
        input_specs = _validate_input_struct(normalized["inputs"])
        outputs = _validate_output_declarations(normalized["outputs"], input_specs)
    except Rejected as exc:
        return {"ok": False, "error_code": exc.code, "executed": False, **exc.details}

    if cancelled is not None and cancelled():
        return {"ok": False, "error_code": "cancelled", "executed": False, "saved_files": []}
    status = isolation_status()
    if not status.get("ok"):
        return _isolation_failure(normalized["request_id"], status.get("reason", ""), status.get("detail", ""))
    if any(item.get("filename") for item in outputs) and export_dir is None:
        return {"ok": False, "error_code": "invalid_arguments", "field": "outputs",
                "reason": "export_directory_unavailable", "executed": False,
                "message": "输出带 filename 需要已授权导出目录。"}

    if export_dir is not None:
        planned = set()
        for item in outputs:
            if item.get("filename"):
                target = Path(export_dir) / item["filename"]
                if target in planned or target.exists():
                    return {"ok": False, "error_code": "file_exists", "executed": False,
                            "request_id": normalized["request_id"], "path": str(target), "saved_files": []}
                planned.add(target)

    try:
        prepared_inputs = []
        for spec in input_specs:
            resolved = resolve_inputs(spec)
            if not isinstance(resolved, Mapping) or "data" not in resolved:
                raise Rejected("input_unavailable", field=spec["name"])
            item = dict(spec)
            item["data"] = np.asarray(resolved["data"], dtype=np.float64)
            item["axes"] = list(resolved.get("axes") or [])
            prepared_inputs.append(item)
    except Rejected as exc:
        return {"ok": False, "error_code": exc.code, "executed": False, **exc.details}
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "error_code": "input_unavailable", "executed": False, "message": str(exc)[:200]}

    arrays, request = _build_process_arrays(prepared_inputs, outputs, normalized["params"])
    total_bytes = sum(int(array.nbytes) for array in arrays.values())
    if total_bytes > MAX_INPUT_BYTES:
        return {"ok": False, "error_code": "input_too_large", "executed": False,
                "bytes": int(total_bytes), "limit": int(MAX_INPUT_BYTES)}
    if cancelled is not None and cancelled():
        return {"ok": False, "error_code": "cancelled", "executed": False, "saved_files": []}
    try:
        base = Path(storage.allocate_temp("oneshot") if storage is not None
                    else tempfile.mkdtemp(prefix=WORK_PREFIX))
    except Exception as exc:
        return _isolation_failure(normalized["request_id"], "launch_failed", str(exc)[:200])
    runner = None
    started = time.monotonic()
    try:
        try:
            runner = (runner_factory or _RestrictedRunner)(base, timeout)
            exit_code, result = runner.execute(base / "work", code=normalized["code"],
                                               request=request, arrays=arrays, cancelled=cancelled)
        except Rejected as exc:
            if exc.code == "isolation_unavailable":
                return _isolation_failure(normalized["request_id"], "launch_failed", str(exc.details))
            return {"ok": False, "error_code": exc.code, "executed": False, **exc.details}
        except Exception as exc:  # noqa: BLE001 - 启动失败如实报告不支持，不降级
            return _isolation_failure(normalized["request_id"], "launch_failed", str(exc)[:200])
        state = str(result.get("state") or "exited")
        if state == "cancelled" or (cancelled is not None and cancelled()):
            return {"ok": False, "error_code": "cancelled", "executed": True, "saved_files": [],
                    "request_id": normalized["request_id"]}
        if state == "terminated":
            return {"ok": False, "error_code": "timeout", "executed": True,
                    "request_id": normalized["request_id"], "seconds": round(float(timeout), 3)}
        if exit_code != 0:
            try:
                _child_failure(base / "work", exit_code)
            except Rejected as exc:
                return {"ok": False, "error_code": exc.code, "executed": True,
                        "request_id": normalized["request_id"], **exc.details}
        try:
            arrays_out = _read_outputs(base / "work" / "result.npz", outputs)
        except Rejected as exc:
            return {"ok": False, "error_code": exc.code, "executed": True,
                    "request_id": normalized["request_id"], **exc.details}
        summary_outputs: Dict[str, Any] = {}
        saved_files: List[str] = []
        artifacts = []
        for item in outputs:
            array = arrays_out[item["index"]]
            entry = _numeric_summary(array)
            entry["unit"] = item["unit"]
            entry["axes"] = list(item["axes"])
            summary_outputs[item["name"]] = entry
            if item.get("filename") and export_dir is not None:
                target = Path(export_dir) / item["filename"]
                if cancelled is not None and cancelled():
                    return {"ok": False, "error_code": "cancelled", "executed": True,
                            "request_id": normalized["request_id"], "saved_files": saved_files,
                            "partial": bool(saved_files), "artifacts": artifacts}
                try:
                    target.parent.mkdir(parents=True, exist_ok=True)
                    with target.open("xb") as stream:
                        np.savez(stream, output=array)
                    saved_files.append(str(target))
                    artifacts.append({"kind": "file", "ref": target.name, "bytes_written": target.stat().st_size})
                except OSError as exc:
                    return {"ok": False, "error_code": "file_exists" if isinstance(exc, FileExistsError)
                            else "write_unknown", "executed": True, "request_id": normalized["request_id"],
                            "path": str(target), "saved_files": saved_files, "partial": bool(saved_files),
                            "artifacts": artifacts}
        return {
            "ok": True,
            "executed": True,
            "request_id": normalized["request_id"],
            "code_info": code_info,
            "outputs": summary_outputs,
            "saved_files": saved_files,
            "artifacts": artifacts,
            "duration": round(time.monotonic() - started, 3),
            "isolation": "restricted_process",
        }
    finally:
        try:
            if hasattr(runner, "close"):
                runner.close()
        finally:
            try:
                shutil.rmtree(base, ignore_errors=True)
            finally:
                if storage is not None:
                    try:
                        storage.release_temp(str(base))
                    except Exception:
                        # A revoked plugin proxy leaves the lease with kernel shutdown.
                        pass


__all__ = ["run_oneshot", "isolation_status", "FakeRunner", "_validate_code", "MAX_CURVES", "expected_rank_for"]
