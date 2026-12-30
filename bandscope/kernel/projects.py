# -*- coding: utf-8 -*-
"""可编辑插件工程目录、50 份修订快照与基线冲突检测（2.0 协议）。

只做静态检查，绝不导入工程里的 Python 代码；所有写入原子替换，并在
``.revisions/<plugin_id>/<编号>/`` 留存最多 50 份完整快照。
"""
from __future__ import annotations

import ast
import difflib
import fnmatch
import hashlib
import json
import keyword
import os
import re
import shutil
import stat
import threading
import time
import uuid
from dataclasses import dataclass, field
from functools import wraps
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

from bandscope.contracts.errors import ErrorCode
from bandscope.contracts.plugin import (
    API_VERSION,
    MANIFEST_VERSION,
    PLUGIN_ID_PATTERN,
    PluginManifestV2,
    PluginOrigin,
    validate_plugin_id,
)
from bandscope.contracts.agent import ACTION_ACCESS_MIN_APP, ACTION_ACCESS_VERSION
from bandscope.kernel import compat as compat_module
from bandscope.kernel import manifest as manifest_module

INDEX_FILENAME = ".index.json"
REVISIONS_DIRNAME = ".revisions"
MAX_REVISIONS = 50
MAX_PROJECT_FILES = 512
MAX_PROJECT_BYTES = 64 * 1024 * 1024
MAX_TEXT_FILE_BYTES = 2 * 1024 * 1024

_FILE_ATTRIBUTE_REPARSE_POINT = 0x400
_ROOT_LOCKS_GUARD = threading.Lock()
_ROOT_LOCKS: Dict[str, threading.RLock] = {}


def _lock_for_root(root: Path) -> threading.RLock:
    try:
        key = os.path.normcase(os.path.normpath(str(root.resolve(strict=False))))
    except OSError:
        key = os.path.normcase(os.path.normpath(str(root)))
    with _ROOT_LOCKS_GUARD:
        lock = _ROOT_LOCKS.get(key)
        if lock is None:
            lock = threading.RLock()
            _ROOT_LOCKS[key] = lock
        return lock


def _serialized_change(method):
    """Keep validation, publication and the shared revision index in one transaction."""
    @wraps(method)
    def change(store, *args, **kwargs):
        with _lock_for_root(store.root):
            return method(store, *args, **kwargs)
    return change


IGNORED_DIR_NAMES = frozenset({
    "__pycache__",
    ".git",
    ".pytest_cache",
    ".mypy_cache",
    ".revisions",
    ".bandscope",
    ".local",
    ".venv",
    "venv",
    "node_modules",
})
IGNORED_FILENAMES = frozenset({INDEX_FILENAME, ".bandscope-builds.json"})
IGNORED_SUFFIXES = (".pyc", ".pyo", ".pyd", ".so", ".dll")
FORBIDDEN_BUNDLED_LIBRARIES = ("numpy", "PyQt5", "vtk", "vtkmodules", "pyvista", "cupy", "torch")

_SAFE_RELATIVE_PATTERN = re.compile(r"^[^/\\][^\\]*$")


class ProjectError(Exception):
    """工程操作错误（稳定 ``code`` 字符串）。"""

    def __init__(self, code: str, message: str, *, details: Optional[Mapping[str, Any]] = None) -> None:
        super().__init__(message)
        self.code = str(code)
        self.message = str(message)
        self.details = dict(details or {})

    def to_dict(self) -> Dict[str, Any]:
        return {"ok": False, "code": self.code, "message": self.message, "details": dict(self.details)}


@dataclass(frozen=True)
class ProjectInfo:
    plugin_id: str
    name: str
    description: str
    version: str
    path: Path
    modified_at: float
    digest: str
    complete: bool
    error: str = ""
    manifest: Optional[PluginManifestV2] = None


# 已清退的 1.x 旧模块（插件静态检查拦截，防止导入失效旧接口）。
LEGACY_IMPORT_PREFIXES: Tuple[str, ...] = (
    "plugin_api",
    "theme",
    "ui_controls",
    "bandscope.extensions",
    "bandscope.agent",
    "bandscope.app.refactored_app",
    "bandscope.app.qt_bootstrap",
    "bandscope.ui.settings_dialog",
    "bandscope.ui.result_workspace",
    "bandscope.ui.view_grid",
    "bandscope.ui.page_tree",
    "bandscope.ui.source_switcher",
    "bandscope.ui.view_mime",
    "bandscope.ui.blank_control_page",
    "bandscope.ui.axis_assignment_dialog",
    "bandscope.ui.drawing_ratio_dialog",
    "bandscope.ui.canvas_overlay",
    "bandscope.ui.view_frame_overlay",
    "bandscope.ui.plot_coordinate_tooltip",
    "bandscope.ui.axis_title_controller",
    "bandscope.ui.slice_locator",
    "bandscope.ui.page_render_control",
    "bandscope.ui.camera_view_controls",
    "bandscope.ui.levels_controls",
    "bandscope.ui.colormap_selector",
    "bandscope.ui.opacity_controls",
    "bandscope.ui.opacity_interpolation_switch",
    "bandscope.ui.rotation_dial",
    "bandscope.ui.axis_interval_bar",
    "bandscope.ui.axis_interval_controller",
    "bandscope.ui.timeline_bar",
    "bandscope.ui.denoise_pipeline",
    "bandscope.ui.denoise_control_utils",
    "bandscope.ui.crop_controls",
    "bandscope.ui.selection_box_controls",
    "bandscope.ui.interactive_crop_box",
    "bandscope.ui.enhancement_controls",
    "bandscope.ui.path_slice_controls",
    "bandscope.ui.momentum_calibration_dialog",
    "bandscope.ui.energy_calibration_dialog",
    "bandscope.ui.agent_cards",
    "bandscope.ui.agent_common",
    "bandscope.ui.agent_config",
    "bandscope.ui.agent_dialog",
    "bandscope.ui.agent_export_dialog",
    "bandscope.ui.agent_pet",
    "bandscope.ui.agent_settings",
)

_BLOCKING_EXIT_CALLS = frozenset({"sys.exit", "os._exit"})
_DANGEROUS_GLOBAL_HOOKS = frozenset({"sys.excepthook", "os.kill"})

PRIVATE_IMPORT_PREFIXES: Tuple[str, ...] = (
    "bandscope.app",
    "bandscope.builtin",
    "bandscope.kernel",
    "bandscope.rendering.render_core",
)

_BLOCKING_CALL_TARGETS = frozenset({
    "time.sleep",
    "subprocess.run",
    "subprocess.check_call",
    "subprocess.check_output",
    "urllib.request.urlopen",
    "PyQt5.QtCore.QThread.sleep",
    "PyQt5.QtCore.QThread.msleep",
    "PyQt5.QtCore.QThread.usleep",
    "QtCore.QThread.sleep",
    "QtCore.QThread.msleep",
    "QtCore.QThread.usleep",
    "QThread.sleep",
    "QThread.msleep",
    "QThread.usleep",
})

_OPEN_CALL_TARGETS = frozenset({"open", "io.open"})
_JSON_CALL_TARGETS = frozenset({"json.loads", "json.load"})
_BROAD_EXCEPTIONS = frozenset({"Exception", "BaseException"})
_OS_EXCEPTIONS = frozenset({"OSError", "IOError", "FileNotFoundError", "PermissionError", *_BROAD_EXCEPTIONS})
_JSON_EXCEPTIONS = frozenset({"ValueError", "JSONDecodeError", "json.JSONDecodeError", *_BROAD_EXCEPTIONS})


def _segment_matches(name: str, prefix: str) -> bool:
    return name == prefix or name.startswith(prefix + ".")


def _char_column(source_lines: Sequence[str], lineno: Optional[int], col_offset: Optional[int]) -> Optional[int]:
    """Convert Python AST UTF-8 byte col_offset to 1-based Unicode character column."""
    if lineno is None or lineno < 1:
        return None
    if col_offset is None or col_offset < 0:
        return None
    if lineno <= len(source_lines):
        raw_line = source_lines[lineno - 1].encode("utf-8", errors="replace")
        try:
            return len(raw_line[:col_offset].decode("utf-8", errors="replace")) + 1
        except Exception:
            return col_offset + 1
    return col_offset + 1


def _make_diagnostic(
    rule_id: str,
    severity: str,
    path: str,
    line: Optional[int],
    column: Optional[int],
    message: str,
    suggestion: str,
) -> Dict[str, Any]:
    return {
        "rule_id": str(rule_id),
        "severity": "error" if severity == "error" else "warning",
        "path": str(path).replace("\\", "/"),
        "line": int(line) if isinstance(line, int) and line >= 1 else None,
        "column": int(column) if isinstance(column, int) and column >= 1 else None,
        "message": str(message),
        "suggestion": str(suggestion),
    }


def _build_import_aliases(tree: ast.Module) -> Dict[str, str]:
    """Map local names to fully qualified module/symbol paths from module-level imports."""
    aliases: Dict[str, str] = {}
    for node in tree.body:
        if isinstance(node, ast.Import):
            for alias in node.names:
                local = alias.asname or alias.name.split(".")[0]
                if alias.asname:
                    aliases[local] = alias.name
                else:
                    aliases[local] = local
        elif isinstance(node, ast.ImportFrom):
            if node.level == 0 and node.module:
                for alias in node.names:
                    if alias.name == "*":
                        continue
                    local = alias.asname or alias.name
                    aliases[local] = f"{node.module}.{alias.name}"
    return aliases


def _resolve_dotted(node: ast.AST, aliases: Mapping[str, str]) -> str:
    dotted = _dotted_name(node)
    if not dotted:
        return ""
    parts = dotted.split(".")
    head = parts[0]
    if head in aliases:
        resolved = aliases[head]
        return ".".join([resolved] + parts[1:]) if len(parts) > 1 else resolved
    return dotted


def _exception_names_from_handler(handler: ast.ExceptHandler, aliases: Mapping[str, str]) -> Optional[set]:
    """Return caught exception names, or None when bare except (catches everything)."""
    if handler.type is None:
        return None
    names: set = set()
    items = handler.type.elts if isinstance(handler.type, ast.Tuple) else [handler.type]
    for item in items:
        dotted = _resolve_dotted(item, aliases)
        if dotted:
            names.add(dotted)
            names.add(dotted.rsplit(".", 1)[-1])
    return names


def _handler_covers(active_handlers: Sequence[Optional[set]], expected: set) -> bool:
    for names in active_handlers:
        if names is None:
            return True
        if names & expected:
            return True
    return False


def _is_pyqt_slot_decorator(dec: ast.AST, aliases: Mapping[str, str]) -> bool:
    target = dec.func if isinstance(dec, ast.Call) else dec
    resolved = _resolve_dotted(target, aliases)
    return resolved == "pyqtSlot" or resolved.endswith(".pyqtSlot")


def _dotted_name(node: ast.AST) -> str:
    parts: List[str] = []
    current = node
    while isinstance(current, ast.Attribute):
        parts.append(current.attr)
        current = current.value
    if isinstance(current, ast.Name):
        parts.append(current.id)
        return ".".join(reversed(parts))
    return ""


def _scan_ast_safety(
    source: str,
    relative: str,
    *,
    plugin_id: str = "",
    entry_class: str = "",
) -> Tuple[List[str], List[str], List[Dict[str, Any]]]:
    """轻量 AST 安全与兼容检查：返回 (阻断问题, 告警, 结构化诊断)。"""
    problems: List[str] = []
    warnings: List[str] = []
    diagnostics: List[Dict[str, Any]] = []
    try:
        tree = ast.parse(source, filename=relative)
    except SyntaxError:
        return problems, warnings, diagnostics

    source_lines = source.splitlines()
    aliases = _build_import_aliases(tree)

    def _add_error(rule_id: str, node: ast.AST, message: str, suggestion: str) -> None:
        line = getattr(node, "lineno", None)
        col = _char_column(source_lines, line, getattr(node, "col_offset", None))
        problems.append(message)
        diagnostics.append(_make_diagnostic(rule_id, "error", relative, line, col, message, suggestion))

    def _add_warning(rule_id: str, node: ast.AST, message: str, suggestion: str) -> None:
        line = getattr(node, "lineno", None)
        col = _char_column(source_lines, line, getattr(node, "col_offset", None))
        warnings.append(message)
        diagnostics.append(_make_diagnostic(rule_id, "warning", relative, line, col, message, suggestion))

    def _matches_legacy(name: str) -> bool:
        return any(_segment_matches(name, prefix) for prefix in LEGACY_IMPORT_PREFIXES)

    def _is_private_module(name: str) -> Optional[str]:
        for prefix in PRIVATE_IMPORT_PREFIXES:
            if _segment_matches(name, prefix):
                return prefix
        if name.startswith("plugins."):
            parts = name.split(".")
            if len(parts) >= 2:
                other_id = parts[1]
                if other_id and (not plugin_id or other_id != plugin_id):
                    return f"plugins.{other_id}"
        return None

    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if _matches_legacy(alias.name):
                    _add_error(
                        "legacy_import", node,
                        f"{relative} 第 {node.lineno} 行导入了已移除的 1.x 旧模块：{alias.name}",
                        "请改用 bandscope.contracts.* 公共契约或通过 PluginContext 获取服务。",
                    )
                else:
                    private = _is_private_module(alias.name)
                    if private is not None:
                        _add_error(
                            "private_import", node,
                            f"{relative} 第 {node.lineno} 行直接导入了宿主私有模块或其他插件：{alias.name}",
                            "请改用 bandscope.contracts.* 公共契约、PluginContext 服务或共享控件 bandscope.ui。",
                        )
        elif isinstance(node, ast.ImportFrom):
            if node.level == 0 and node.module:
                if _matches_legacy(node.module):
                    _add_error(
                        "legacy_import", node,
                        f"{relative} 第 {node.lineno} 行导入了已移除的 1.x 旧模块：{node.module}",
                        "请改用 bandscope.contracts.* 公共契约或通过 PluginContext 获取服务。",
                    )
                    continue
                mod_private = _is_private_module(node.module)
                if mod_private is not None:
                    _add_error(
                        "private_import", node,
                        f"{relative} 第 {node.lineno} 行直接导入了宿主私有模块或其他插件：{node.module}",
                        "请改用 bandscope.contracts.* 公共契约、PluginContext 服务或共享控件 bandscope.ui。",
                    )
                    continue
                # Split imports: e.g. `from bandscope import builtin` / `from bandscope.rendering import render_core` / `from plugins import other`
                for alias in node.names:
                    if alias.name == "*":
                        continue
                    combined = f"{node.module}.{alias.name}"
                    if _matches_legacy(combined):
                        _add_error(
                            "legacy_import", node,
                            f"{relative} 第 {node.lineno} 行导入了已移除的 1.x 旧模块：{combined}",
                            "请改用 bandscope.contracts.* 公共契约或通过 PluginContext 获取服务。",
                        )
                    elif _is_private_module(combined) is not None:
                        _add_error(
                            "private_import", node,
                            f"{relative} 第 {node.lineno} 行直接导入了宿主私有模块或其他插件：{combined}",
                            "请改用 bandscope.contracts.* 公共契约、PluginContext 服务或共享控件 bandscope.ui。",
                        )
        elif isinstance(node, ast.Call):
            dotted = _dotted_name(node.func)
            if dotted in _BLOCKING_EXIT_CALLS:
                _add_error(
                    "process_exit", node,
                    f"{relative} 第 {node.lineno} 行调用了 {dotted}()，插件不得终止宿主进程。",
                    "请移除退出调用，改为返回错误状态或通过异常/消息向用户报告。",
                )
            elif dotted == "qInstallMessageHandler" or dotted.endswith(".qInstallMessageHandler"):
                _add_warning(
                    "global_hook", node,
                    f"{relative} 第 {node.lineno} 行调用了 {dotted}()，可能覆盖宿主 Qt 日志钩子。",
                    "请使用标准 logging 或 PluginContext 日志接口，避免替换全局 Qt 日志钩子。",
                )
            elif dotted in _DANGEROUS_GLOBAL_HOOKS:
                _add_warning(
                    "global_hook", node,
                    f"{relative} 第 {node.lineno} 行调用了 {dotted}()，可能影响宿主进程稳定性。",
                    "请移除对宿主进程级钩子或信号的控制。",
                )
        elif isinstance(node, ast.Assign):
            for target in node.targets:
                if _dotted_name(target) == "sys.excepthook":
                    _add_warning(
                        "global_hook", node,
                        f"{relative} 第 {node.lineno} 行改写了 sys.excepthook，可能覆盖宿主崩溃拦截钩子。",
                        "请移除对 sys.excepthook 的改写，在插件自身边界捕获并报告异常。",
                    )

    # 仅对模块顶层的 exit() / quit() 报错，避免误伤类方法或普通测试代码。
    for stmt in tree.body:
        if isinstance(stmt, ast.Expr) and isinstance(stmt.value, ast.Call):
            if isinstance(stmt.value.func, ast.Name) and stmt.value.func.id in ("exit", "quit"):
                _add_error(
                    "process_exit", stmt,
                    f"{relative} 第 {stmt.lineno} 行顶层调用了 {stmt.value.func.id}()，插件不得终止宿主进程。",
                    "请移除顶层退出调用。",
                )

    # Helper: walk statements inside a function without descending into nested def/async def/lambda/class.
    def _walk_direct_blocking(stmts: Sequence[ast.stmt]) -> None:
        stack: List[ast.AST] = list(reversed(stmts))
        while stack:
            cur = stack.pop()
            if isinstance(cur, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda, ast.ClassDef)):
                continue
            if isinstance(cur, ast.Call):
                resolved = _resolve_dotted(cur.func, aliases)
                if resolved in _BLOCKING_CALL_TARGETS:
                    _add_warning(
                        "blocking_activate", cur,
                        f"{relative} 第 {cur.lineno} 行在 activate() 中同步调用了可能阻塞主线程的 {resolved}()。",
                        "请将耗时等待或外部调用移至后台任务或定时回调，避免阻塞宿主启动与界面响应。",
                    )
            for child in reversed(list(ast.iter_child_nodes(cur))):
                stack.append(child)

    def _walk_slot_unguarded(stmts: Sequence[ast.stmt], active_handlers: Tuple[Optional[set], ...]) -> None:
        for stmt in stmts:
            if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda, ast.ClassDef)):
                continue
            if isinstance(stmt, ast.Try):
                new_handlers = tuple(
                    _exception_names_from_handler(h, aliases) for h in stmt.handlers
                )
                # Note: try/finally with NO except handlers adds nothing to active_handlers!
                body_handlers = active_handlers + new_handlers if new_handlers else active_handlers
                _walk_slot_unguarded(stmt.body, body_handlers)
                for h in stmt.handlers:
                    _walk_slot_unguarded(h.body, active_handlers)
                _walk_slot_unguarded(stmt.orelse, active_handlers)
                _walk_slot_unguarded(stmt.finalbody, active_handlers)
                continue
            if isinstance(stmt, ast.Raise):
                expected: set = set(_BROAD_EXCEPTIONS)
                if isinstance(stmt.exc, ast.Call):
                    rname = _resolve_dotted(stmt.exc.func, aliases)
                    if rname:
                        expected.add(rname)
                        expected.add(rname.rsplit(".", 1)[-1])
                elif isinstance(stmt.exc, (ast.Name, ast.Attribute)):
                    rname = _resolve_dotted(stmt.exc, aliases)
                    if rname:
                        expected.add(rname)
                        expected.add(rname.rsplit(".", 1)[-1])
                if not _handler_covers(active_handlers, expected):
                    _add_warning(
                        "unguarded_slot", stmt,
                        f"{relative} 第 {stmt.lineno} 行 Qt 槽函数中存在未受保护的 raise 语句。",
                        "请在槽边界捕获具体异常并向用户报告错误状态（不要静默吞掉异常）。",
                    )
                continue
            # Scan expressions inside this statement (skip nested scopes).
            expr_stack: List[ast.AST] = list(reversed(list(ast.iter_child_nodes(stmt))))
            body_stmts: List[ast.stmt] = []
            while expr_stack:
                cur = expr_stack.pop()
                if isinstance(cur, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda, ast.ClassDef)):
                    continue
                if isinstance(cur, ast.stmt):
                    body_stmts.append(cur)
                    continue
                if isinstance(cur, ast.Call):
                    resolved = _resolve_dotted(cur.func, aliases)
                    if resolved in _OPEN_CALL_TARGETS and not _handler_covers(active_handlers, _OS_EXCEPTIONS):
                        _add_warning(
                            "unguarded_slot", cur,
                            f"{relative} 第 {cur.lineno} 行 Qt 槽函数中调用了 {resolved}() 但未捕获文件异常。",
                            "请在槽边界捕获 OSError 等具体异常并向用户报告错误状态，禁止静默忽略异常。",
                        )
                    elif resolved in _JSON_CALL_TARGETS and not _handler_covers(active_handlers, _JSON_EXCEPTIONS):
                        _add_warning(
                            "unguarded_slot", cur,
                            f"{relative} 第 {cur.lineno} 行 Qt 槽函数中调用了 {resolved}() 但未捕获 JSON 解析异常。",
                            "请在槽边界捕获 ValueError / json.JSONDecodeError 并向用户报告错误状态，禁止静默忽略异常。",
                        )
                for child in reversed(list(ast.iter_child_nodes(cur))):
                    expr_stack.append(child)
            if body_stmts:
                _walk_slot_unguarded(body_stmts, active_handlers)

    # Rule 2: blocking_activate (only in entry class activate() when entry_class is specified)
    for node in tree.body:
        if isinstance(node, ast.ClassDef):
            if entry_class and node.name == entry_class:
                for item in node.body:
                    if isinstance(item, ast.FunctionDef) and item.name == "activate":
                        _walk_direct_blocking(item.body)
            elif not entry_class:
                for item in node.body:
                    if isinstance(item, ast.FunctionDef) and item.name == "activate":
                        _walk_direct_blocking(item.body)

    # Rule 3: unguarded_slot (@pyqtSlot or same-class .connect(self.method))
    for node in ast.walk(tree):
        if isinstance(node, ast.ClassDef):
            connected_methods: set = set()
            for sub in ast.walk(node):
                if isinstance(sub, ast.Call) and isinstance(sub.func, ast.Attribute) and sub.func.attr == "connect":
                    for arg in sub.args:
                        if isinstance(arg, ast.Attribute) and isinstance(arg.value, ast.Name) and arg.value.id == "self":
                            connected_methods.add(arg.attr)
            for item in node.body:
                if isinstance(item, ast.FunctionDef):
                    is_slot = item.name in connected_methods or any(
                        _is_pyqt_slot_decorator(dec, aliases) for dec in item.decorator_list
                    )
                    if is_slot:
                        _walk_slot_unguarded(item.body, ())
        elif isinstance(node, ast.FunctionDef):
            # Module-level function explicitly decorated with @pyqtSlot
            if any(_is_pyqt_slot_decorator(dec, aliases) for dec in node.decorator_list):
                # Avoid double-scanning class methods already checked above
                is_top = node in tree.body
                if is_top:
                    _walk_slot_unguarded(node.body, ())

    return problems, warnings, diagnostics


@dataclass(frozen=True)
class ProjectCheck:
    ok: bool
    problems: Tuple[str, ...] = ()
    warnings: Tuple[str, ...] = ()
    manifest: Optional[PluginManifestV2] = None
    digest: str = ""
    files: Tuple[str, ...] = ()
    diagnostics: Tuple[Dict[str, Any], ...] = ()

    def to_dict(self) -> Dict[str, Any]:
        return {
            "ok": self.ok,
            "problems": list(self.problems),
            "warnings": list(self.warnings),
            "diagnostics": [dict(item) for item in self.diagnostics],
            "digest": self.digest,
            "files": list(self.files),
        }


@dataclass(frozen=True)
class RevisionInfo:
    revision: int
    digest: str
    created_at: float
    summary: str = ""
    ok: bool = True


@dataclass(frozen=True)
class WriteResult:
    relative: str
    digest: str
    project_digest: str
    revision: int
    created: bool


@dataclass(frozen=True)
class ImportResult:
    plugin_id: str
    path: Path
    digest: str
    manifest: PluginManifestV2


def default_project_root() -> Path:
    override = os.environ.get("BANDSCOPE_PROJECT_ROOT", "").strip()
    if override:
        return Path(override)
    base = os.environ.get("LOCALAPPDATA")
    root = Path(base) if base else (Path.home() / "AppData" / "Local")
    return root / "BandScope" / "plugin-projects"


def _now() -> float:
    return time.time()


def validate_relative_path(relative_path: Any) -> str:
    if not isinstance(relative_path, str):
        raise ProjectError("invalid", "文件相对路径必须是字符串。")
    text = relative_path.replace("\\", "/").strip()
    if not text or text.startswith("/") or text.endswith("/"):
        raise ProjectError("invalid", f"非法文件相对路径：{relative_path!r}")
    parts = text.split("/")
    for part in parts:
        if not part or part in (".", ".."):
            raise ProjectError("invalid", f"非法文件相对路径：{relative_path!r}")
        if part.startswith("."):
            raise ProjectError("invalid", f"不允许写入隐藏路径：{relative_path!r}")
    if parts[0] in IGNORED_DIR_NAMES or parts[-1] in IGNORED_FILENAMES:
        raise ProjectError("invalid", f"不允许写入保留路径：{relative_path!r}")
    return text


def file_sha256(data: bytes) -> str:
    return hashlib.sha256(bytes(data)).hexdigest()


def files_digest(files: Mapping[str, bytes]) -> str:
    """与打包/试用共用的确定性内容摘要。"""
    digest = hashlib.sha256()
    for name in sorted(files):
        data = bytes(files[name])
        digest.update(str(name).encode("utf-8"))
        digest.update(b"\0")
        digest.update(str(len(data)).encode("ascii"))
        digest.update(b"\0")
        digest.update(data)
        digest.update(b"\0")
    return digest.hexdigest()


def _ignored_name(name: str) -> bool:
    if name in IGNORED_FILENAMES:
        return True
    if name.endswith(IGNORED_SUFFIXES):
        return True
    return False


def decode_strict_utf8(data: bytes) -> Tuple[str, bool]:
    """Decode strict UTF-8 text (allowing optional BOM, rejecting NUL bytes)."""
    raw = bytes(data)
    if b"\x00" in raw:
        raise ProjectError("unsupported_text", "文件包含 NUL 字节，不支持作为文本读取或编辑。")
    has_bom = raw.startswith(b"\xef\xbb\xbf")
    payload = raw[3:] if has_bom else raw
    try:
        return payload.decode("utf-8", errors="strict"), has_bom
    except UnicodeDecodeError as exc:
        raise ProjectError("unsupported_text", "文件不是有效的 UTF-8 文本。") from exc


def resolve_safe_relative_path(root: Path, relative_path: Any, *, allow_missing: bool = False) -> Tuple[str, Path]:
    """Strictly validate a project-relative POSIX path and verify no symlink/junction/escape."""
    root = Path(root)
    if not isinstance(relative_path, str):
        raise ProjectError("invalid", "文件相对路径必须是字符串。")
    if (not relative_path or relative_path.strip() != relative_path
            or relative_path.startswith(("/", "\\")) or relative_path.endswith(("/", "\\"))
            or "\\" in relative_path or ":" in relative_path
            or any(ord(ch) < 32 for ch in relative_path)):
        raise ProjectError("invalid", "非法文件相对路径。")
    parts = relative_path.split("/")
    for index, part in enumerate(parts):
        if not part or part in (".", ".."):
            raise ProjectError("invalid", "非法文件相对路径。")
        if part.startswith("."):
            raise ProjectError("invalid", "不允许访问隐藏路径。")
        if index < len(parts) - 1 and part in IGNORED_DIR_NAMES:
            raise ProjectError("invalid", "不允许访问保留路径。")
    if parts[0] in IGNORED_DIR_NAMES or parts[-1] in IGNORED_FILENAMES:
        raise ProjectError("invalid", "不允许访问保留路径。")
    if not root.is_dir():
        raise ProjectError("not_found", "找不到工程目录。")
    if _is_symlink_or_junction(root):
        raise ProjectError("symlink", "工程根目录不能是符号链接或联接点。")
    try:
        root_real = root.resolve(strict=True)
    except OSError as exc:
        raise ProjectError("invalid", "无法解析工程根目录。") from exc
    current = root
    for index, part in enumerate(parts):
        current = current / part
        exists = False
        try:
            current.lstat()
            exists = True
        except OSError:
            exists = False
        if exists:
            if _is_symlink_or_junction(current):
                raise ProjectError("symlink", "工程路径不能包含符号链接或联接点。")
            if index < len(parts) - 1 and not current.is_dir():
                raise ProjectError("invalid", "目标父路径不是目录。")
    try:
        target_real = current.resolve(strict=False)
    except OSError as exc:
        raise ProjectError("invalid", "无法解析目标文件路径。") from exc
    if target_real == root_real or not target_real.is_relative_to(root_real):
        raise ProjectError("invalid", "文件路径越界。")
    if not allow_missing:
        if not current.is_file():
            raise ProjectError("not_found", f"找不到文件：{relative_path}")
    elif current.exists() and not current.is_file():
        raise ProjectError("invalid", f"目标路径不是普通文件：{relative_path}")
    return relative_path, current


def _is_symlink_or_junction(path: Path) -> bool:
    try:
        if path.is_symlink():
            return True
    except OSError:
        return True
    checker = getattr(path, "is_junction", None)
    if callable(checker):
        try:
            if checker():
                return True
        except OSError:
            return True
    try:
        st = os.lstat(path)
        if stat.S_ISLNK(st.st_mode):
            return True
        attrs = getattr(st, "st_file_attributes", 0)
        if attrs & _FILE_ATTRIBUTE_REPARSE_POINT:
            return True
    except OSError:
        return True
    return False


def _read_tree(root: Path, *, enforce_limits: bool = True, reject_symlinks: bool = False) -> Dict[str, bytes]:
    root = Path(root)
    if not root.is_dir():
        raise ProjectError("not_found", f"找不到目录：{root}")
    if reject_symlinks and _is_symlink_or_junction(root):
        raise ProjectError("symlink", "工程根目录不能是符号链接或联接点。")
    root_real: Optional[Path] = None
    if reject_symlinks:
        try:
            root_real = root.resolve(strict=True)
        except OSError as exc:
            raise ProjectError("invalid", "无法解析工程根目录。") from exc
    files: Dict[str, bytes] = {}
    total = 0

    def _on_walk_error(exc: OSError) -> None:
        if reject_symlinks:
            raise ProjectError("invalid", f"扫描工程目录失败：{exc.strerror or type(exc).__name__}") from exc

    for current, dirnames, filenames in os.walk(root, onerror=_on_walk_error, followlinks=False):
        current_path = Path(current)
        kept_dirs: List[str] = []
        for name in sorted(dirnames):
            full = current_path / name
            if name in IGNORED_DIR_NAMES or name.startswith("."):
                continue
            if _is_symlink_or_junction(full):
                if reject_symlinks:
                    raise ProjectError("symlink", f"工程不能包含符号链接或联接点：{full.name}")
                continue
            kept_dirs.append(name)
        dirnames[:] = kept_dirs
        for name in sorted(filenames):
            if name.startswith(".") or _ignored_name(name):
                continue
            full = current_path / name
            if _is_symlink_or_junction(full):
                if reject_symlinks:
                    raise ProjectError("symlink", f"工程不能包含符号链接或联接点：{full.name}")
                continue
            relative = full.relative_to(root).as_posix()
            if root_real is not None:
                try:
                    full_real = full.resolve(strict=True)
                except OSError as exc:
                    raise ProjectError("invalid", f"无法解析文件 {relative}。") from exc
                if not full_real.is_relative_to(root_real):
                    raise ProjectError("invalid", f"文件路径越界：{relative}")
            try:
                data = full.read_bytes()
            except OSError as exc:
                raise ProjectError("invalid", f"无法读取文件 {relative}：{exc}") from exc
            total += len(data)
            if enforce_limits:
                if len(files) + 1 > MAX_PROJECT_FILES:
                    raise ProjectError("limit", f"工程文件数超过上限 {MAX_PROJECT_FILES}。")
                if total > MAX_PROJECT_BYTES:
                    raise ProjectError("limit", "工程总大小超过 64 MiB 上限。")
            files[relative] = data
    return files


def _atomic_write(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f".{path.name}.{uuid.uuid4().hex}.tmp")
    try:
        temporary.write_bytes(data)
        os.replace(temporary, path)
    except BaseException:
        try:
            temporary.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def _write_tree(directory: Path, files: Mapping[str, bytes]) -> None:
    directory.mkdir(parents=True, exist_ok=True)
    for relative, data in sorted(files.items()):
        target = directory / relative
        _atomic_write(target, bytes(data))


def compute_tree_digest(directory: str | Path) -> str:
    """计算工程目录的内容摘要（供试用、自测与基线绑定共用）。"""
    return files_digest(_read_tree(Path(directory), enforce_limits=False))


def check_project_directory(
    directory: str | Path,
    *,
    app_version: str = compat_module.KERNEL_APP_VERSION,
    expected_plugin_id: Optional[str] = None,
) -> ProjectCheck:
    """静态检查工程目录（清单、入口、语法、链接、大小、依赖），不导入任何代码。"""
    root = Path(directory)
    problems: List[str] = []
    diagnostics: List[Dict[str, Any]] = []
    if not root.is_dir():
        msg = f"找不到工程目录：{root}"
        return ProjectCheck(
            ok=False,
            problems=(msg,),
            diagnostics=(_make_diagnostic("project_missing", "error", "", None, None, "找不到工程目录。", "请核实工程路径是否存在。"),),
        )
    try:
        files = _read_tree(root, enforce_limits=True, reject_symlinks=True)
    except ProjectError as exc:
        return ProjectCheck(
            ok=False,
            problems=(exc.message,),
            diagnostics=(_make_diagnostic("project_invalid", "error", "", None, None, exc.message, "请检查工程目录结构与符号链接限制。"),),
        )
    manifest: Optional[PluginManifestV2] = None
    loaded = manifest_module.load_manifest_dir(root, origin=PluginOrigin.LOCAL_UNSIGNED, app_version=app_version)
    if not loaded.ok or loaded.manifest is None:
        msg = f"{loaded.code}: {loaded.message}"
        problems.append(msg)
        diagnostics.append(_make_diagnostic(
            str(loaded.code or "manifest_invalid"), "error", "plugin.json", None, None, msg,
            "请按 2.0 清单规范修正 plugin.json。",
        ))
    else:
        manifest = loaded.manifest
        if expected_plugin_id is not None and manifest.id != expected_plugin_id:
            msg = f"工程目录 {root.name} 与清单 id {manifest.id} 不一致。"
            problems.append(msg)
            diagnostics.append(_make_diagnostic(
                "plugin_id_mismatch", "error", "plugin.json", None, None, msg,
                "请保持工程目录名与 plugin.json 中的 id 一致。",
            ))
    entry_module, entry_symbol = ("", "")
    if manifest is not None:
        entry_module, entry_symbol = manifest_module.split_entry_point(manifest)
    entry_rel = f"{entry_module.replace('.', '/')}.py" if entry_module else ""
    effective_pid = manifest.id if manifest is not None else (expected_plugin_id or "")
    warnings: List[str] = []
    for relative, data in files.items():
        if relative.endswith(".py"):
            source = data.decode("utf-8-sig", errors="replace")
            try:
                compile(source, relative, "exec", dont_inherit=True)
            except SyntaxError as exc:
                msg = f"{relative} 语法错误：第 {exc.lineno} 行 {exc.msg}"
                problems.append(msg)
                diagnostics.append(_make_diagnostic(
                    "syntax_error", "error", relative, exc.lineno, exc.offset, msg,
                    "请修正 Python 语法错误后重新检查。",
                ))
            else:
                target_entry_class = entry_symbol if (entry_rel and relative == entry_rel) else ""
                ast_problems, ast_warnings, ast_diags = _scan_ast_safety(
                    source, relative,
                    plugin_id=effective_pid,
                    entry_class=target_entry_class,
                )
                problems.extend(ast_problems)
                warnings.extend(ast_warnings)
                diagnostics.extend(ast_diags)
        if relative == "plugin.json":
            continue
        # 禁止夹带主程序已提供的依赖（顶层同名模块或目录）。
        head = relative.split("/")[0]
        stem = head.split(".")[0]
        if stem in FORBIDDEN_BUNDLED_LIBRARIES:
            msg = f"工程不能自带主程序已提供的依赖：{head}"
            problems.append(msg)
            diagnostics.append(_make_diagnostic(
                "forbidden_bundled_library", "error", relative, None, None, msg,
                "请移除自带的宿主公共库，直接从运行环境导入。",
            ))
    if manifest is not None and entry_rel not in files:
        msg = f"找不到入口模块：{entry_rel}"
        problems.append(msg)
        diagnostics.append(_make_diagnostic(
            "missing_entry_module", "error", entry_rel, None, None, msg,
            "请确认 plugin.json 的 entry_point 指向工程内存在的模块。",
        ))
    # Sort and deduplicate diagnostics deterministically.
    seen_diags: set = set()
    ordered_diags: List[Dict[str, Any]] = []
    for item in sorted(
        diagnostics,
        key=lambda d: (str(d.get("path") or ""), int(d.get("line") or 0), int(d.get("column") or 0), str(d.get("rule_id") or "")),
    ):
        key = (item.get("rule_id"), item.get("severity"), item.get("path"), item.get("line"), item.get("column"), item.get("message"))
        if key in seen_diags:
            continue
        seen_diags.add(key)
        ordered_diags.append(item)
    return ProjectCheck(
        ok=not problems,
        problems=tuple(problems),
        warnings=tuple(warnings),
        manifest=manifest,
        digest=files_digest(files),
        files=tuple(sorted(files)),
        diagnostics=tuple(ordered_diags),
    )


class ProjectStore:
    """插件制作工程仓库（所有公开方法都不导入插件 Python 代码）。"""

    def __init__(self, root: Optional[str | Path] = None, *, app_version: str = compat_module.KERNEL_APP_VERSION) -> None:
        self.root = Path(root) if root is not None else default_project_root()
        self.app_version = str(app_version or compat_module.KERNEL_APP_VERSION)

    # ------------------------------------------------------------------ 索引
    @property
    def index_path(self) -> Path:
        return self.root / INDEX_FILENAME

    def _read_index(self) -> Dict[str, Any]:
        try:
            payload = json.loads(self.index_path.read_text(encoding="utf-8-sig"))
        except (OSError, ValueError):
            return {"version": 1, "projects": {}}
        if not isinstance(payload, dict) or not isinstance(payload.get("projects"), dict):
            return {"version": 1, "projects": {}}
        payload.setdefault("version", 1)
        return payload

    def _write_index(self, payload: Mapping[str, Any]) -> None:
        data = (json.dumps(dict(payload), ensure_ascii=False, indent=2) + "\n").encode("utf-8")
        _atomic_write(self.index_path, data)

    def _entry(self, payload: Dict[str, Any], plugin_id: str, *, create: bool = False) -> Optional[Dict[str, Any]]:
        projects = payload.setdefault("projects", {})
        entry = projects.get(plugin_id)
        if not isinstance(entry, dict):
            if not create:
                return None
            entry = {"created_at": _now(), "modified_at": 0.0, "revisions": []}
            projects[plugin_id] = entry
        entry.setdefault("revisions", [])
        return entry

    def _revision_dir(self, plugin_id: str, revision: int) -> Path:
        return self.root / REVISIONS_DIRNAME / plugin_id / f"{int(revision):06d}"

    def _prune_revisions(self, plugin_id: str, revisions: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        while len(revisions) > MAX_REVISIONS:
            removed = revisions.pop(0)
            try:
                revision = int(removed.get("revision") or 0)
                shutil.rmtree(self._revision_dir(plugin_id, revision), ignore_errors=True)
            except (TypeError, ValueError):
                pass
        return revisions

    def _snapshot(self, plugin_id: str, root: Path, *, summary: str, ok: bool,
                  raise_on_error: bool = False) -> RevisionInfo:
        payload = self._read_index()
        entry = self._entry(payload, plugin_id, create=True)
        assert entry is not None
        revisions = [item for item in entry.get("revisions", []) if isinstance(item, dict)]
        next_revision = max([int(item.get("revision") or 0) for item in revisions] or [0]) + 1
        try:
            files = _read_tree(root, enforce_limits=False, reject_symlinks=raise_on_error)
            digest = files_digest(files)
            revision_dir = self._revision_dir(plugin_id, next_revision)
            if revision_dir.exists():
                shutil.rmtree(revision_dir, ignore_errors=True)
            _write_tree(revision_dir, files)
        except (ProjectError, OSError):
            if raise_on_error:
                raise
            digest = ""
        stamp = _now()
        record = {
            "revision": next_revision,
            "digest": digest,
            "created_at": stamp,
            "summary": str(summary or ""),
            "ok": bool(ok),
        }
        revisions.append(record)
        revisions = self._prune_revisions(plugin_id, revisions)
        entry["revisions"] = revisions
        entry["modified_at"] = stamp
        if ok and digest:
            entry["last_good_revision"] = next_revision
        self._write_index(payload)
        return RevisionInfo(
            revision=next_revision,
            digest=digest,
            created_at=stamp,
            summary=str(summary or ""),
            ok=bool(ok),
        )

    def _load_snapshot(self, plugin_id: str, revision: int) -> Dict[str, bytes]:
        directory = self._revision_dir(plugin_id, revision)
        if not directory.is_dir():
            raise ProjectError("not_found", f"找不到修订 {revision} 的快照。")
        return _read_tree(directory, enforce_limits=False)

    # ------------------------------------------------------------------ 查询
    def _project_dir(self, plugin_id: str) -> Path:
        plugin_id = str(plugin_id or "").strip()
        if not PLUGIN_ID_PATTERN.match(plugin_id):
            raise ProjectError("invalid", f"非法插件 ID：{plugin_id!r}")
        return self.root / plugin_id

    def _discover_ids(self) -> List[str]:
        if not self.root.is_dir():
            return []
        ids: List[str] = []
        for child in sorted(self.root.iterdir(), key=lambda item: item.name):
            if child.name.startswith(".") or not child.is_dir() or child.name in IGNORED_DIR_NAMES:
                continue
            if PLUGIN_ID_PATTERN.match(child.name):
                ids.append(child.name)
        return ids

    def _installed_versions(self) -> Dict[str, str]:
        """只读取本地配置中的已安装版本视图（不触碰真实注册表；测试可注入）。"""
        return {}

    def _info_for(self, plugin_id: str, root: Path) -> ProjectInfo:
        loaded = manifest_module.load_manifest_dir(root, origin=PluginOrigin.LOCAL_UNSIGNED, app_version=self.app_version)
        manifest = loaded.manifest if loaded.ok else None
        error = ""
        complete = manifest is not None
        if loaded.manifest is None:
            error = loaded.message
        else:
            if loaded.manifest.id != plugin_id:
                error = f"清单 id「{loaded.manifest.id}」与目录「{plugin_id}」不一致。"
                complete = False
            entry_module, _ = manifest_module.split_entry_point(loaded.manifest)
            if not (root / f"{entry_module.replace('.', '/')}.py").is_file():
                error = f"缺少入口模块：{entry_module.replace('.', '/')}.py"
                complete = False
        try:
            digest = compute_tree_digest(root)
        except ProjectError as exc:
            if not error:
                error = exc.message
            digest = ""
            complete = False
        try:
            modified = max(
                [root.stat().st_mtime]
                + [path.stat().st_mtime for path in root.rglob("*") if path.is_file()]
                or [0.0]
            )
        except OSError:
            modified = 0.0
        return ProjectInfo(
            plugin_id=plugin_id,
            name=manifest.name if manifest is not None else plugin_id,
            description=manifest.description if manifest is not None else "",
            version=manifest.version if manifest is not None else "",
            path=root,
            modified_at=modified,
            digest=digest,
            complete=complete,
            error=error,
            manifest=manifest,
        )

    def list(self) -> List[ProjectInfo]:
        infos = [self._info_for(plugin_id, self.root / plugin_id) for plugin_id in self._discover_ids()]
        infos.sort(key=lambda info: (-info.modified_at, info.plugin_id))
        return infos

    def find(self, query: str) -> List[ProjectInfo]:
        text = str(query or "").strip().casefold()
        if not text:
            return []
        matches: List[Tuple[int, float, ProjectInfo]] = []
        for info in self.list():
            haystacks = (info.plugin_id.casefold(), info.name.casefold())
            if not any(text in value for value in haystacks):
                continue
            rank = 0 if any(text == value for value in haystacks) else (
                1 if any(value.startswith(text) for value in haystacks) else 2
            )
            matches.append((rank, -info.modified_at, info))
        matches.sort(key=lambda item: (item[0], item[1], item[2].plugin_id))
        return [info for _rank, _modified, info in matches]

    def get(self, plugin_id: str) -> ProjectInfo:
        root = self._project_dir(plugin_id)
        if not root.is_dir():
            raise ProjectError("not_found", f"找不到插件工程「{plugin_id}」。")
        return self._info_for(plugin_id, root)

    def exists(self, plugin_id: str) -> bool:
        try:
            return self._project_dir(plugin_id).is_dir()
        except ProjectError:
            return False

    def digest(self, plugin_id: str) -> str:
        return compute_tree_digest(self._project_dir(plugin_id))

    def list_files(self, plugin_id: str) -> Tuple[str, ...]:
        files = _read_tree(self._project_dir(plugin_id), enforce_limits=False)
        return tuple(sorted(files))

    # ------------------------------------------------------------------ 创建与读写
    @_serialized_change
    def create(self, plugin_id: str, *, name: Optional[str] = None, description: str = "") -> ProjectInfo:
        pid = str(plugin_id or "").strip()
        id_problems = validate_plugin_id(pid, origin=PluginOrigin.LOCAL_UNSIGNED)
        if id_problems:
            raise ProjectError("invalid", "；".join(id_problems))
        root = self.root / pid
        if root.exists():
            raise ProjectError("exists", f"插件工程已存在：{pid}")
        payload = {
            "manifest_version": MANIFEST_VERSION,
            "id": pid,
            "name": (name or pid).strip(),
            "version": "0.1.0",
            "api_version": API_VERSION,
            "requires_app": f">={ACTION_ACCESS_MIN_APP},<3.0.0",
            "action_access": {"version": ACTION_ACCESS_VERSION, "actions": {}},
            "entry_point": "entry:Plugin",
            "description": description or "",
            "author": "User",
            "provides_services": [],
            "consumes_services": [],
            "contributes": {},
            "permissions": [],
            "selftest": {},
        }
        self._publish_scaffold(pid, (json.dumps(payload, ensure_ascii=False, indent=2) + "\n").encode("utf-8"),
                               payload["name"], "entry", "Plugin")
        return self.get(pid)

    @_serialized_change
    def create_from_manifest(self, plugin_id: str, content: str) -> WriteResult:
        """Create the first revision from the approved manifest without an interim default project."""
        try:
            payload = json.loads(content)
        except (TypeError, ValueError, RecursionError) as exc:
            raise ProjectError("manifest_invalid", "无法解析新工程清单。") from exc
        if not isinstance(payload, dict) or payload.get("id") != plugin_id:
            raise ProjectError("manifest_invalid", "清单 id 必须与新建工程一致。")
        check = manifest_module.validate_manifest_payload(
            payload, origin=PluginOrigin.LOCAL_UNSIGNED, app_version=self.app_version)
        if not check.ok or check.manifest is None:
            problems = list(check.problems or ()) or [check.message]
            raise ProjectError("manifest_invalid", "插件清单未通过静态校验：" + "；".join(problems[:4]),
                               details={"problems": problems[:8],
                                        "next_action": "请根据 problems 修正 plugin.json 后重新写入，尚未创建工程。"})
        manifest = check.manifest
        module, symbol = manifest_module.split_entry_point(manifest)
        if keyword.iskeyword(symbol):
            raise ProjectError("manifest_invalid", "入口类名不能使用 Python 关键字。")
        return self._publish_scaffold(plugin_id, content.encode("utf8"), manifest.name, module, symbol)

    def _publish_scaffold(self, pid, content, name, module, symbol):
        """Both callers hold the project-root lock through publication and the initial snapshot."""
        root = self._project_dir(pid)
        entry = validate_relative_path(module.replace(".", "/") + ".py")
        entry_source = (
            "# -*- coding: utf-8 -*-\n"
            "from bandscope.contracts.plugin import BandScopePlugin\n\n\n"
            f"class {symbol}(BandScopePlugin):\n"
            "    def activate(self, ctx):\n"
            "        pass\n"
        )
        files = {"plugin.json": content, entry: entry_source.encode("utf8"),
                 "README.md": f"# {name}\n".encode("utf8")}
        if root.exists() or root.is_symlink():
            raise ProjectError("exists", f"插件工程已存在：{pid}")
        staging = self.root / f".create-{uuid.uuid4().hex}"
        try:
            staging.mkdir(parents=True, exist_ok=False)
            try:
                _write_tree(staging, files)
                if root.exists() or root.is_symlink():
                    raise ProjectError("exists", f"创建时目标工程已出现：{pid}")
                os.rename(staging, root)
            finally:
                if staging.is_dir():
                    shutil.rmtree(staging, ignore_errors=True)
        except OSError as exc:
            if root.exists():
                raise ProjectError("exists", f"插件工程已存在：{pid}") from exc
            raise ProjectError("invalid", f"创建工程失败：{exc}") from exc
        try:
            revision = self._snapshot(pid, root, summary="create", ok=True, raise_on_error=True)
        except (OSError, ProjectError) as exc:
            raise ProjectError("write_unknown", "工程已创建，但初始修订未能确认。请回读原工程，不要另建副本。",
                               details={"executed": True, "partial": True, "project_id": pid,
                                        "path": "plugin.json", "retryable": False}) from exc
        return WriteResult(relative="plugin.json", digest=file_sha256(content),
                           project_digest=revision.digest, revision=revision.revision, created=True)

    def read_file_bytes_checked(
        self,
        plugin_id: str,
        relative: str,
        *,
        max_bytes: Optional[int] = None,
    ) -> Tuple[str, bytes, str]:
        """Read raw bytes strictly inside the project root (no links, no escapes, optional size cap)."""
        root = self._project_dir(plugin_id)
        rel, target = resolve_safe_relative_path(root, relative, allow_missing=False)
        if max_bytes is not None:
            try:
                size = target.stat().st_size
            except OSError as exc:
                raise ProjectError("invalid", f"无法读取文件信息：{rel}") from exc
            if size > int(max_bytes):
                raise ProjectError("limit", f"文件 {rel} 大小超过文本上限（{int(max_bytes)} 字节）。")
        try:
            data = target.read_bytes()
        except OSError as exc:
            raise ProjectError("invalid", f"无法读取文件：{rel}") from exc
        if max_bytes is not None and len(data) > int(max_bytes):
            raise ProjectError("limit", f"文件 {rel} 大小超过文本上限（{int(max_bytes)} 字节）。")
        return rel, data, file_sha256(data)

    def scan_files(self, plugin_id: str) -> Tuple[Dict[str, bytes], str]:
        """Strictly read project files enforcing limits and rejecting symlinks/junctions/escapes."""
        root = self._project_dir(plugin_id)
        if not root.is_dir():
            raise ProjectError("not_found", f"找不到插件工程「{plugin_id}」。")
        files = _read_tree(root, enforce_limits=True, reject_symlinks=True)
        return files, files_digest(files)

    def replace_file_with_baseline(
        self,
        plugin_id: str,
        relative: str,
        *,
        expected_baseline: str,
        transform: Callable[[bytes], bytes],
        summary: str = "edit",
        max_bytes: int = MAX_TEXT_FILE_BYTES,
        before_commit: Optional[Callable[[str, str, str], None]] = None,
    ) -> WriteResult:
        """Atomically edit an existing file under a per-root lock with strict file-digest baseline check."""
        lock = _lock_for_root(self.root)
        with lock:
            root = self._project_dir(plugin_id)
            if not root.is_dir():
                raise ProjectError("not_found", f"找不到插件工程「{plugin_id}」。")
            rel, target = resolve_safe_relative_path(root, relative, allow_missing=False)
            try:
                size = target.stat().st_size
            except OSError as exc:
                raise ProjectError("invalid", f"无法读取文件信息：{rel}") from exc
            if size > int(max_bytes):
                raise ProjectError("limit", f"文件 {rel} 大小超过编辑上限（{int(max_bytes)} 字节）。")
            try:
                old_bytes = target.read_bytes()
            except OSError as exc:
                raise ProjectError("invalid", f"无法读取文件：{rel}") from exc
            if len(old_bytes) > int(max_bytes):
                raise ProjectError("limit", f"文件 {rel} 大小超过编辑上限（{int(max_bytes)} 字节）。")
            current_file = file_sha256(old_bytes)
            if str(expected_baseline) != current_file:
                raise ProjectError(
                    "conflict",
                    f"文件 {rel} 在基线之外被修改，写入已拒绝（不静默覆盖）。",
                    details={
                        "current_file_digest": current_file,
                        "expected_baseline": str(expected_baseline),
                    },
                )
            new_bytes = bytes(transform(old_bytes))
            if len(new_bytes) > int(max_bytes):
                raise ProjectError("limit", f"修改后文件 {rel} 大小超过编辑上限（{int(max_bytes)} 字节）。")
            new_digest = file_sha256(new_bytes)
            # Re-verify root, parents, and target right before committing.
            rel, target = resolve_safe_relative_path(root, rel, allow_missing=False)
            if before_commit is not None:
                before_commit(rel, current_file, new_digest)
                # The callback may re-enter the store or yield to an external editor.
                rel, target = resolve_safe_relative_path(root, rel, allow_missing=False)
                if target.read_bytes() != old_bytes:
                    raise ProjectError("conflict", f"确认期间文件 {rel} 已变化，请重新读取后再修改。")
            _atomic_write(target, new_bytes)
            try:
                revision = self._snapshot(plugin_id, root, summary=summary, ok=True, raise_on_error=True)
            except BaseException as exc:
                raise ProjectError(
                    "write_unknown",
                    f"文件 {rel} 已尝试写入，但修订快照或索引记录失败，请核实后重试。",
                    details={
                        "project_id": plugin_id,
                        "path": rel,
                        "old_file_digest": current_file,
                        "expected_new_digest": new_digest,
                    },
                ) from exc
            return WriteResult(
                relative=rel,
                digest=new_digest,
                project_digest=revision.digest,
                revision=revision.revision,
                created=False,
            )

    def verify_edit_outcome(
        self,
        plugin_id: str,
        relative: str,
        expected_new_digest: str,
        *,
        revision: Optional[int] = None,
    ) -> Dict[str, Any]:
        """Confirm an uncertain edit ONLY when both the live file and revision snapshot match."""
        expected = str(expected_new_digest or "").strip()
        if not expected:
            return {"confirmed": False, "file_matches": False, "revision_matches": False, "revision": None}
        actual_digest = ""
        file_matches = False
        try:
            rel, _data, actual_digest = self.read_file_bytes_checked(plugin_id, relative)
            file_matches = (actual_digest == expected)
        except ProjectError:
            rel = str(relative or "")
            file_matches = False
        matched_revision: Optional[int] = None
        revision_digest = ""
        revision_matches = False
        try:
            revs = list(reversed(self.revisions(plugin_id)))
            candidates = [int(revision)] if revision is not None else [item.revision for item in revs if item.ok]
            for rev_no in candidates:
                rev_dir = self._revision_dir(plugin_id, rev_no)
                if not rev_dir.is_dir():
                    continue
                try:
                    _rrel, rev_target = resolve_safe_relative_path(rev_dir, rel, allow_missing=False)
                    rev_digest = file_sha256(rev_target.read_bytes())
                except (ProjectError, OSError):
                    continue
                if rev_digest == expected:
                    matched_revision = rev_no
                    revision_digest = rev_digest
                    revision_matches = True
                    break
        except Exception:
            revision_matches = False
        return {
            "confirmed": bool(file_matches and revision_matches),
            "file_matches": file_matches,
            "revision_matches": revision_matches,
            "revision": matched_revision,
            "actual_file_digest": actual_digest,
            "revision_file_digest": revision_digest,
        }

    def read_file(self, plugin_id: str, relative: str, *, encoding: Optional[str] = None) -> Any:
        root = self._project_dir(plugin_id)
        rel = validate_relative_path(relative)
        target = root / rel
        if not target.is_file():
            raise ProjectError("not_found", f"找不到文件：{rel}")
        data = target.read_bytes()
        if encoding is None:
            return data
        return data.decode(encoding)

    def file_digest(self, plugin_id: str, relative: str) -> str:
        root = self._project_dir(plugin_id)
        rel = validate_relative_path(relative)
        target = root / rel
        if not target.is_file():
            raise ProjectError("not_found", f"找不到文件：{rel}")
        return file_sha256(target.read_bytes())

    @_serialized_change
    def write_file(
        self,
        plugin_id: str,
        relative: str,
        content: Any,
        *,
        baseline_digest: Optional[str] = None,
        summary: str = "write",
    ) -> WriteResult:
        root = self._project_dir(plugin_id)
        if not root.is_dir():
            raise ProjectError("not_found", f"找不到插件工程「{plugin_id}」。")
        rel = validate_relative_path(relative)
        data = content.encode("utf-8") if isinstance(content, str) else bytes(content)
        target = root / rel
        created = not target.exists()
        if baseline_digest is not None:
            current_file = file_sha256(target.read_bytes()) if target.is_file() else ""
            current_project = compute_tree_digest(root)
            if baseline_digest not in (current_file, current_project):
                raise ProjectError(
                    "conflict",
                    f"文件 {rel} 在基线之外被修改，写入已拒绝（不静默覆盖）。",
                    details={
                        "current_file_digest": current_file,
                        "current_project_digest": current_project,
                        "expected_baseline": str(baseline_digest),
                    },
                )
        _atomic_write(target, data)
        revision = self._snapshot(plugin_id, root, summary=summary, ok=True)
        return WriteResult(
            relative=rel,
            digest=file_sha256(data),
            project_digest=revision.digest,
            revision=revision.revision,
            created=created,
        )

    @_serialized_change
    def delete_file(self, plugin_id: str, relative: str, *, baseline_digest: Optional[str] = None) -> WriteResult:
        root = self._project_dir(plugin_id)
        if not root.is_dir():
            raise ProjectError("not_found", f"找不到插件工程「{plugin_id}」。")
        rel = validate_relative_path(relative)
        target = root / rel
        if not target.is_file():
            raise ProjectError("not_found", f"找不到文件：{rel}")
        if baseline_digest is not None:
            current_file = file_sha256(target.read_bytes())
            current_project = compute_tree_digest(root)
            if baseline_digest not in (current_file, current_project):
                raise ProjectError("conflict", f"文件 {rel} 在基线之外被修改，删除已拒绝。")
        target.unlink()
        revision = self._snapshot(plugin_id, root, summary=f"delete:{rel}", ok=True)
        return WriteResult(
            relative=rel,
            digest="",
            project_digest=revision.digest,
            revision=revision.revision,
            created=False,
        )

    def check(self, plugin_id: str) -> ProjectCheck:
        root = self._project_dir(plugin_id)
        if not root.is_dir():
            raise ProjectError("not_found", f"找不到插件工程「{plugin_id}」。")
        return check_project_directory(root, app_version=self.app_version, expected_plugin_id=plugin_id)

    # ------------------------------------------------------------------ 修订
    def revisions(self, plugin_id: str) -> List[RevisionInfo]:
        plugin_id = str(plugin_id or "").strip()
        entry = self._entry(self._read_index(), plugin_id)
        if entry is None:
            return []
        result: List[RevisionInfo] = []
        for item in entry.get("revisions", []):
            if not isinstance(item, dict):
                continue
            try:
                result.append(
                    RevisionInfo(
                        revision=int(item.get("revision") or 0),
                        digest=str(item.get("digest") or ""),
                        created_at=float(item.get("created_at") or 0.0),
                        summary=str(item.get("summary") or ""),
                        ok=bool(item.get("ok", True)),
                    )
                )
            except (TypeError, ValueError):
                continue
        return result

    @_serialized_change
    def restore(self, plugin_id: str, revision: int) -> ProjectInfo:
        root = self._project_dir(plugin_id)
        if not root.is_dir():
            raise ProjectError("not_found", f"找不到插件工程「{plugin_id}」。")
        files = self._load_snapshot(plugin_id, int(revision))
        # 先清掉工作树里的工程文件（保留索引与修订目录），再写入快照。
        for relative in list(_read_tree(root, enforce_limits=False)):
            try:
                (root / relative).unlink()
            except OSError:
                pass
        _write_tree(root, files)
        self._snapshot(plugin_id, root, summary=f"restore:{int(revision)}", ok=True)
        return self.get(plugin_id)

    def diff(self, plugin_id: str, relative: Optional[str] = None) -> str:
        root = self._project_dir(plugin_id)
        entry = self._entry(self._read_index(), plugin_id)
        revisions = [item for item in (entry or {}).get("revisions", []) if isinstance(item, dict)]
        if not revisions:
            raise ProjectError("not_found", "没有可用于比对的修订快照。")
        good = [item for item in revisions if item.get("ok")]
        base_record = good[-2] if len(good) >= 2 else good[-1]
        base_files = self._load_snapshot(plugin_id, int(base_record.get("revision") or 0))
        current_files = _read_tree(root, enforce_limits=False)
        names = sorted(set(base_files) | set(current_files))
        if relative is not None:
            rel = validate_relative_path(relative)
            names = [item for item in names if item == rel]
        chunks: List[str] = []
        for name in names:
            before = base_files.get(name, b"").decode("utf-8", errors="replace").splitlines(keepends=True)
            after = current_files.get(name, b"").decode("utf-8", errors="replace").splitlines(keepends=True)
            if before == after:
                continue
            chunks.extend(
                difflib.unified_diff(before, after, fromfile=f"a/{name}", tofile=f"b/{name}")
            )
        return "".join(chunks)

    # ------------------------------------------------------------------ 导入与删除
    def import_folder(
        self, source_dir: str | Path, *, plugin_id: Optional[str] = None,
        expected_digest: Optional[str] = None,
        before_publish: Optional[Callable[[], None]] = None,
    ) -> ImportResult:
        """Stage and verify the copy, then recheck the caller's live grant before publication."""
        source = Path(source_dir)
        if not source.is_dir():
            raise ProjectError("not_found", f"找不到要导入的文件夹：{source}")
        self.root.mkdir(parents=True, exist_ok=True)
        staging = self.root / f".import-{uuid.uuid4().hex}"
        try:
            files = _read_tree(source, enforce_limits=True, reject_symlinks=True)
            if expected_digest is not None and files_digest(files) != expected_digest:
                raise ProjectError("conflict", "确认后工程内容已变更，请刷新后重新选择。")
            _write_tree(staging, files)
            check = check_project_directory(staging, app_version=self.app_version, expected_plugin_id=plugin_id)
            if not check.ok or check.manifest is None:
                problems = "；".join(check.problems[:3])
                diag_rules = {str(item.get("rule_id") or "") for item in check.diagnostics if item.get("severity") == "error"}
                code = "invalid"
                if "reserved_plugin_id" in diag_rules or "reserved_plugin_id:" in problems:
                    code = "reserved"
                elif "legacy_api_unsupported" in diag_rules or "legacy_api_unsupported" in problems:
                    code = "legacy_api_unsupported"
                raise ProjectError(code, f"导入的工程未通过静态检查：{problems}")
            manifest = check.manifest
            pid = plugin_id or manifest.id
            target = self.root / pid
            with _lock_for_root(self.root):
                if target.exists():
                    raise ProjectError("exists", f"目标工程已存在：{pid}（不覆盖、不改插件 ID）。")
                if before_publish is not None:
                    before_publish()
                    if target.exists():
                        raise ProjectError("exists", f"目标工程已存在：{pid}（不覆盖、不改插件 ID）。")
                os.replace(staging, target)
                self._snapshot(pid, target, summary="import", ok=True)
                return ImportResult(plugin_id=pid, path=target, digest=compute_tree_digest(target), manifest=manifest)
        except BaseException:
            shutil.rmtree(staging, ignore_errors=True)
            raise

    @_serialized_change
    def remove(self, plugin_id: str) -> None:
        root = self._project_dir(plugin_id)
        if not root.is_dir():
            raise ProjectError("not_found", f"找不到插件工程「{plugin_id}」。")
        shutil.rmtree(root)
        shutil.rmtree(self.root / REVISIONS_DIRNAME / plugin_id, ignore_errors=True)
        payload = self._read_index()
        projects = payload.get("projects")
        if isinstance(projects, dict):
            projects.pop(plugin_id, None)
            self._write_index(payload)


# --------------------------------------------------------------------------- 扩展点与业务贡献最小工程模板（阶段 5）

TEMPLATE_KIND_DEFINE_POINT = "define_point"
TEMPLATE_KIND_DENOISE_METHOD = "denoise_method"
TEMPLATE_KIND_DATA_READER = "data_reader"
TEMPLATE_KIND_EXPORTER = "exporter"

EXTENSION_TEMPLATE_KINDS: Tuple[str, ...] = (
    TEMPLATE_KIND_DEFINE_POINT,
    TEMPLATE_KIND_DENOISE_METHOD,
    TEMPLATE_KIND_DATA_READER,
    TEMPLATE_KIND_EXPORTER,
)


def build_extension_template_files(
    plugin_id: str,
    *,
    template_kind: str,
    name: str = "",
    point_name: str = "models",
    target_point: str = "",
    target_version: str = ">=1,<2",
    author: str = "Developer",
) -> Dict[str, str]:
    """生成带有动作范围及双自测的最小可运行扩展工程。"""
    pid = str(plugin_id or "").strip()
    pid_err = validate_plugin_id(pid)
    if pid_err:
        raise ProjectError("invalid", f"插件 ID 不合法：{pid!r}（{pid_err}）")
    kind = str(template_kind or "").strip().lower()
    if kind not in EXTENSION_TEMPLATE_KINDS:
        raise ProjectError("invalid", f"未知的扩展模板类型：{template_kind!r}")
    display_name = str(name or pid)
    min_requires_app = f">={ACTION_ACCESS_MIN_APP},<3.0.0"

    if kind == TEMPLATE_KIND_DEFINE_POINT:
        full_point = f"{pid}:{point_name}"
        manifest_obj = {
            "manifest_version": MANIFEST_VERSION,
            "id": pid,
            "name": display_name,
            "version": "1.0.0",
            "api_version": API_VERSION,
            "requires_app": min_requires_app,
            "entry_point": "entry:Plugin",
            "description": f"定义自定义扩展点 {full_point} 并消费受控贡献的最小模板。",
            "author": author,
            "provides_services": [],
            "consumes_services": [],
            "contributes": {},
            "extensions": {
                "defines": [
                    {"id": full_point, "version": "1.0", "description": "自定义扩展点"}
                ]
            },
            "permissions": [],
            "selftest": {"numeric": "tests/selftest.json", "interaction": "tests/ui_selftest.py"},
        }
        entry_py = (
            "from bandscope.contracts.plugin import BandScopePlugin, PluginContext\n\n"
            f"POINT_ID = {full_point!r}\n\n"
            "class Plugin(BandScopePlugin):\n"
            "    def activate(self, ctx: PluginContext) -> None:\n"
            "        self._ctx = ctx\n"
            "        ctx.extensions.define_point(POINT_ID, version='1.0', description='自定义扩展点')\n\n"
            "    def list_items(self):\n"
            "        return self._ctx.extensions.list(POINT_ID, available_only=True)\n\n"
            "    def run_item(self, contribution_id: str, value: float) -> float:\n"
            "        handle = self._ctx.extensions.resolve(POINT_ID, contribution_id)\n"
            "        return float(handle.invoke(value))\n\n"
            "    def deactivate(self) -> None:\n"
            "        self._ctx = None\n"
        )
        example = dict(inputs={"x": [1, 2, 3]}, params={"scale": 2}, expected={"y": [2, 4, 6]})
        numeric_body = (
            "    handler = SimpleNamespace(invoke=lambda x: x * params['scale'])\n"
            "    hub = SimpleNamespace(define_point=lambda *a, **k: None, resolve=lambda *a: handler)\n"
            "    plugin = Plugin()\n"
            "    plugin.activate(SimpleNamespace(extensions=hub))\n"
            "    return {'y': [plugin.run_item('sample:double', x) for x in inputs['x']]}\n"
        )
    elif kind == TEMPLATE_KIND_DENOISE_METHOD:
        cid = f"{pid}:gain"
        point = target_point or "ext.denoise_methods"
        manifest_obj = {
            "manifest_version": MANIFEST_VERSION,
            "id": pid,
            "name": display_name,
            "version": "1.0.0",
            "api_version": API_VERSION,
            "requires_app": min_requires_app,
            "entry_point": "entry:Plugin",
            "description": "向 ext.denoise_methods 贡献自定义去噪算法的最小模板。",
            "author": author,
            "provides_services": [],
            "consumes_services": [],
            "contributes": {},
            "extensions": {
                "contributes": [
                    {
                        "point": point,
                        "id": cid,
                        "version": "1.0",
                        "accepts": target_version,
                        "entry": "gain",
                        "display_name": display_name,
                    }
                ]
            },
            "permissions": ["read_data"],
            "selftest": {"numeric": "tests/selftest.json", "interaction": "tests/ui_selftest.py"},
        }
        entry_py = (
            "import numpy as np\n"
            "from bandscope.contracts.params import ParameterFieldSpec, ParameterSchema\n"
            "from bandscope.contracts.plugin import BandScopePlugin, PluginContext\n\n"
            f"POINT_ID = {point!r}\n"
            f"CONTRIB_ID = {cid!r}\n\n"
            "class Plugin(BandScopePlugin):\n"
            "    def activate(self, ctx: PluginContext) -> None:\n"
            "        schema = ParameterSchema(\n"
            "            fields=(ParameterFieldSpec(key='gain', label='增益', kind='float', default=1.0, min_value=0.01, max_value=100.0),),\n"
            "        )\n"
            "        def _apply(req):\n"
            "            gain = float(req.params.get('gain', 1.0))\n"
            "            return np.asarray(req.array, dtype=np.float32) * gain\n"
            "        ctx.extensions.register(\n"
            "            POINT_ID, CONTRIB_ID, _apply, version='1.0', accepts='>=1,<2',\n"
            f"            entry='gain', display_name={display_name!r}, metadata={{'schema': schema}},\n"
            "        )\n"
        )
        example = dict(inputs={"x": [1, 2, 3]}, params={"gain": 2}, expected={"y": [2, 4, 6]})
        numeric_body = (
            "    handlers = []\n"
            "    hub = SimpleNamespace(register=lambda p, c, fn, **kw: handlers.append(fn))\n"
            "    Plugin().activate(SimpleNamespace(extensions=hub))\n"
            "    return {'y': handlers[0](SimpleNamespace(array=inputs['x'], params=params))}\n"
        )
    elif kind == TEMPLATE_KIND_DATA_READER:
        cid = f"{pid}:reader"
        manifest_obj = {
            "manifest_version": MANIFEST_VERSION,
            "id": pid,
            "name": display_name,
            "version": "1.0.0",
            "api_version": API_VERSION,
            "requires_app": min_requires_app,
            "entry_point": "entry:Plugin",
            "description": "向 ext.data_readers 贡献第三方多数据集读取器的最小模板。",
            "author": author,
            "provides_services": [],
            "consumes_services": [],
            "contributes": {},
            "extensions": {
                "contributes": [
                    {
                        "point": "ext.data_readers",
                        "id": cid,
                        "version": "1.0",
                        "accepts": target_version,
                        "entry": "reader",
                        "display_name": display_name,
                    }
                ]
            },
            "permissions": ["read_data"],
            "selftest": {"numeric": "tests/selftest.json", "interaction": "tests/ui_selftest.py"},
        }
        entry_py = (
            "from pathlib import Path\n"
            "import numpy as np\n"
            "from bandscope.contracts.data import AxisSpec, DatasetCandidate, PreparedDatasetResult, ReaderProbeResult\n"
            "from bandscope.contracts.plugin import BandScopePlugin, PluginContext\n"
            "from bandscope.contracts.services import EXT_DATA_READERS\n\n"
            f"CONTRIB_ID = {cid!r}\n\n"
            "class Plugin(BandScopePlugin):\n"
            "    def activate(self, ctx: PluginContext) -> None:\n"
            "        def _handler(req):\n"
            "            action = str(req.get('action') or 'read')\n"
            "            path = Path(str(req.get('path') or ''))\n"
            "            if action == 'probe':\n"
            "                return ReaderProbeResult(CONTRIB_ID, '自定义格式', path.suffix.lower() == '.custom', priority=15)\n"
            "            if action == 'list_datasets':\n"
            "                return (DatasetCandidate('default', path.stem, (4, 4, 4)),)\n"
            "            arr = np.ones((4, 4, 4), dtype=np.float32)\n"
            "            axes = (\n"
            "                AxisSpec('X', 'kx', 'Å⁻¹', np.linspace(-1, 1, 4), True, True),\n"
            "                AxisSpec('Y', 'ky', 'Å⁻¹', np.linspace(-1, 1, 4), True, True),\n"
            "                AxisSpec('E', 'E', 'eV', np.linspace(-2, 0, 4), True, True),\n"
            "            )\n"
            "            return PreparedDatasetResult(array=arr, axes=axes, dataset_key='default', display_name=path.stem, reader_id=CONTRIB_ID)\n"
            "        ctx.extensions.register(\n"
            "            EXT_DATA_READERS, CONTRIB_ID, _handler, version='1.0', accepts='>=1,<2',\n"
            f"            entry='reader', display_name={display_name!r}, metadata={{'extensions': ['.custom'], 'priority': 15}},\n"
            "        )\n"
        )
        example = dict(inputs={}, params={"path": "sample.custom"}, expected={"shape": [4, 4, 4], "sum": 64})
        numeric_body = (
            "    handlers = []\n"
            "    hub = SimpleNamespace(register=lambda p, c, fn, **kw: handlers.append(fn))\n"
            "    Plugin().activate(SimpleNamespace(extensions=hub))\n"
            "    read = handlers[0]\n"
            "    assert read(dict(params, action='probe')).can_read\n"
            "    data = read(dict(params, action='read')).array\n"
            "    return {'shape': data.shape, 'sum': data.sum()}\n"
        )
    else:  # TEMPLATE_KIND_EXPORTER
        fmt_id = f"{pid}_fmt"
        manifest_obj = {
            "manifest_version": MANIFEST_VERSION,
            "id": pid,
            "name": display_name,
            "version": "1.0.0",
            "api_version": API_VERSION,
            "requires_app": min_requires_app,
            "entry_point": "entry:Plugin",
            "description": "向 ext.exporters 贡献带范围声明的外部导出器的最小模板。",
            "author": author,
            "provides_services": [],
            "consumes_services": [
                {"service_id": "core.export", "version": ">=2.0,<3.0", "optional": True}
            ],
            "contributes": {"exporters": [f"{pid}.exporter"]},
            "permissions": ["read_data", "file_write"],
            "selftest": {"numeric": "tests/selftest.json", "interaction": "tests/ui_selftest.py"},
        }
        entry_py = (
            "import json\n"
            "from pathlib import Path\n"
            "import numpy as np\n"
            "from bandscope.contracts.errors import ErrorCode\n"
            "from bandscope.contracts.persistence import ExportReceipt\n"
            "from bandscope.contracts.plugin import BandScopePlugin, PluginContext\n"
            "from bandscope.contracts.services import EXT_EXPORTERS\n\n"
            "class _Exporter:\n"
            f"    exporter_id = {f'{pid}.exporter'!r}\n"
            f"    display_name = {display_name!r}\n"
            f"    supported_formats = ({fmt_id!r},)\n"
            "    supported_scopes = ('page_raw', 'source_processed')\n"
            "    applicable_data_kinds = ('2d', '3d', '4d')\n\n"
            "    def export(self, page, format_id, snapshot, target_path, *, overwrite=False):\n"
            "        raw = json.dumps({'shape': list(np.asarray(snapshot.array).shape)}).encode('utf-8')\n"
            "        Path(target_path).write_bytes(raw)\n"
            "        return ExportReceipt(True, ErrorCode.OK.value, 'ok', path=str(target_path), format_id=format_id, bytes_written=len(raw))\n\n"
            "class Plugin(BandScopePlugin):\n"
            "    def activate(self, ctx: PluginContext) -> None:\n"
            "        ctx.contribute(EXT_EXPORTERS, _Exporter())\n"
        )
        example = dict(inputs={"x": [[1, 2, 3], [4, 5, 6]]}, params={}, expected={"shape": [2, 3]})
        numeric_body = (
            "    import json\n"
            "    from pathlib import Path\n"
            "    from tempfile import TemporaryDirectory\n"
            "    items = []\n"
            "    Plugin().activate(SimpleNamespace(contribute=lambda point, item: items.append(item)))\n"
            "    with TemporaryDirectory() as folder:\n"
            "        path = Path(folder) / 'shape.json'\n"
            "        result = items[0].export(None, items[0].supported_formats[0],\n"
            "                                 SimpleNamespace(array=inputs['x']), path)\n"
            "        assert result.ok\n"
            "        return json.loads(path.read_text(encoding='utf-8'))\n"
        )

    manifest_obj["action_access"] = {"version": ACTION_ACCESS_VERSION, "actions": {}}
    numeric_spec = {
        "schema": 1,
        "entry": "numeric_selftest.py",
        "function": "run",
        "tests": [dict(name=kind, **example)],
    }
    numeric_py = (
        "from types import SimpleNamespace\n"
        "from entry import Plugin\n\n"
        "def run(inputs, params):\n"
        + numeric_body
    )
    ui_selftest = (
        "def run(driver):\n"
        "    assert driver.workspace()['plugin_active']\n"
        "    assert driver.trigger_hot_reload()['ok']\n"
        "    assert driver.workspace()['plugin_active']\n"
        "    assert driver.unload_plugin()['ok']\n"
        "    assert not driver.workspace()['plugin_active']\n"
    )
    return {
        "plugin.json": json.dumps(manifest_obj, ensure_ascii=False, indent=2) + "\n",
        "entry.py": entry_py,
        "tests/selftest.json": json.dumps(numeric_spec, ensure_ascii=False, indent=2) + "\n",
        "numeric_selftest.py": numeric_py,
        "tests/ui_selftest.py": ui_selftest,
    }


def scaffold_extension_project(
    target_dir: str | Path,
    plugin_id: str,
    *,
    template_kind: str,
    name: str = "",
    point_name: str = "models",
    target_point: str = "",
    target_version: str = ">=1,<2",
    author: str = "Developer",
    app_version: str = compat_module.KERNEL_APP_VERSION,
) -> Path:
    """在指定目录写出最小扩展插件工程并进行静态校验。"""
    files = build_extension_template_files(
        plugin_id,
        template_kind=template_kind,
        name=name,
        point_name=point_name,
        target_point=target_point,
        target_version=target_version,
        author=author,
    )
    root = Path(target_dir)
    _write_tree(root, {rel: text.encode("utf-8") for rel, text in files.items()})
    check = check_project_directory(root, app_version=app_version)
    if not check.ok:
        raise ProjectError("invalid", "模板工程静态检查未通过：" + "；".join(check.problems))
    return root
