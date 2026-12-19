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
import os
import re
import shutil
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

from bandscope.contracts.errors import ErrorCode
from bandscope.contracts.plugin import (
    API_VERSION,
    MANIFEST_VERSION,
    PLUGIN_ID_PATTERN,
    PluginManifestV2,
    PluginOrigin,
    REQUIRES_APP,
    validate_plugin_id,
)
from bandscope.kernel import compat as compat_module
from bandscope.kernel import manifest as manifest_module

INDEX_FILENAME = ".index.json"
REVISIONS_DIRNAME = ".revisions"
MAX_REVISIONS = 50
MAX_PROJECT_FILES = 512
MAX_PROJECT_BYTES = 64 * 1024 * 1024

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


def _scan_ast_safety(source: str, relative: str) -> Tuple[List[str], List[str]]:
    """轻量 AST 安全与兼容检查：返回 (阻断问题, 告警)。"""
    problems: List[str] = []
    warnings: List[str] = []
    try:
        tree = ast.parse(source, filename=relative)
    except SyntaxError:
        return problems, warnings

    def _matches_legacy(name: str) -> bool:
        return any(name == prefix or name.startswith(prefix + ".") for prefix in LEGACY_IMPORT_PREFIXES)

    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if _matches_legacy(alias.name):
                    problems.append(f"{relative} 第 {node.lineno} 行导入了已移除的 1.x 旧模块：{alias.name}")
        elif isinstance(node, ast.ImportFrom):
            if node.level == 0 and node.module and _matches_legacy(node.module):
                problems.append(f"{relative} 第 {node.lineno} 行导入了已移除的 1.x 旧模块：{node.module}")
        elif isinstance(node, ast.Call):
            dotted = _dotted_name(node.func)
            if dotted in _BLOCKING_EXIT_CALLS:
                problems.append(f"{relative} 第 {node.lineno} 行调用了 {dotted}()，插件不得终止宿主进程。")
            elif dotted == "qInstallMessageHandler" or dotted.endswith(".qInstallMessageHandler"):
                warnings.append(f"{relative} 第 {node.lineno} 行调用了 {dotted}()，可能覆盖宿主 Qt 日志钩子。")
            elif dotted in _DANGEROUS_GLOBAL_HOOKS:
                warnings.append(f"{relative} 第 {node.lineno} 行调用了 {dotted}()，可能影响宿主进程稳定性。")
        elif isinstance(node, ast.Assign):
            for target in node.targets:
                if _dotted_name(target) == "sys.excepthook":
                    warnings.append(f"{relative} 第 {node.lineno} 行改写了 sys.excepthook，可能覆盖宿主崩溃拦截钩子。")

    # 仅对模块顶层的 exit() / quit() 报错，避免误伤类方法或普通测试代码。
    for stmt in tree.body:
        if isinstance(stmt, ast.Expr) and isinstance(stmt.value, ast.Call):
            if isinstance(stmt.value.func, ast.Name) and stmt.value.func.id in ("exit", "quit"):
                problems.append(f"{relative} 第 {stmt.lineno} 行顶层调用了 {stmt.value.func.id}()，插件不得终止宿主进程。")

    return problems, warnings


@dataclass(frozen=True)
class ProjectCheck:
    ok: bool
    problems: Tuple[str, ...] = ()
    warnings: Tuple[str, ...] = ()
    manifest: Optional[PluginManifestV2] = None
    digest: str = ""
    files: Tuple[str, ...] = ()

    def to_dict(self) -> Dict[str, Any]:
        return {
            "ok": self.ok,
            "problems": list(self.problems),
            "warnings": list(self.warnings),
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
    return False


def _read_tree(root: Path, *, enforce_limits: bool = True, reject_symlinks: bool = False) -> Dict[str, bytes]:
    root = Path(root)
    if not root.is_dir():
        raise ProjectError("not_found", f"找不到目录：{root}")
    files: Dict[str, bytes] = {}
    total = 0
    for current, dirnames, filenames in os.walk(root):
        current_path = Path(current)
        kept_dirs: List[str] = []
        for name in sorted(dirnames):
            full = current_path / name
            if name in IGNORED_DIR_NAMES or name.startswith("."):
                continue
            if _is_symlink_or_junction(full):
                if reject_symlinks:
                    raise ProjectError("symlink", f"工程不能包含符号链接或联接点：{full}")
                continue
            kept_dirs.append(name)
        dirnames[:] = kept_dirs
        for name in sorted(filenames):
            if name.startswith(".") or _ignored_name(name):
                continue
            full = current_path / name
            if _is_symlink_or_junction(full):
                if reject_symlinks:
                    raise ProjectError("symlink", f"工程不能包含符号链接或联接点：{full}")
                continue
            relative = full.relative_to(root).as_posix()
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
    if not root.is_dir():
        return ProjectCheck(ok=False, problems=(f"找不到工程目录：{root}",))
    try:
        files = _read_tree(root, enforce_limits=True, reject_symlinks=True)
    except ProjectError as exc:
        return ProjectCheck(ok=False, problems=(exc.message,))
    manifest: Optional[PluginManifestV2] = None
    loaded = manifest_module.load_manifest_dir(root, origin=PluginOrigin.LOCAL_UNSIGNED, app_version=app_version)
    if not loaded.ok or loaded.manifest is None:
        problems.append(f"{loaded.code}: {loaded.message}")
    else:
        manifest = loaded.manifest
        if expected_plugin_id is not None and manifest.id != expected_plugin_id:
            problems.append(f"工程目录 {root.name} 与清单 id {manifest.id} 不一致。")
    entry_module, _symbol = ("", "")
    if manifest is not None:
        entry_module, _symbol = manifest_module.split_entry_point(manifest)
    warnings: List[str] = []
    for relative, data in files.items():
        if relative.endswith(".py"):
            source = data.decode("utf-8-sig", errors="replace")
            try:
                compile(source, str(root / relative), "exec", dont_inherit=True)
            except SyntaxError as exc:
                problems.append(f"{relative} 语法错误：第 {exc.lineno} 行 {exc.msg}")
            else:
                ast_problems, ast_warnings = _scan_ast_safety(source, relative)
                problems.extend(ast_problems)
                warnings.extend(ast_warnings)
        if relative == "plugin.json":
            continue
        # 禁止夹带主程序已提供的依赖（顶层同名模块或目录）。
        head = relative.split("/")[0]
        stem = head.split(".")[0]
        if stem in FORBIDDEN_BUNDLED_LIBRARIES:
            problems.append(f"工程不能自带主程序已提供的依赖：{head}")
    if manifest is not None:
        entry_rel = f"{entry_module.replace('.', '/')}.py"
        if entry_rel not in files:
            problems.append(f"找不到入口模块：{entry_rel}")
    return ProjectCheck(
        ok=not problems,
        problems=tuple(problems),
        warnings=tuple(warnings),
        manifest=manifest,
        digest=files_digest(files),
        files=tuple(sorted(files)),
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

    def _snapshot(self, plugin_id: str, root: Path, *, summary: str, ok: bool) -> RevisionInfo:
        payload = self._read_index()
        entry = self._entry(payload, plugin_id, create=True)
        assert entry is not None
        revisions = [item for item in entry.get("revisions", []) if isinstance(item, dict)]
        next_revision = max([int(item.get("revision") or 0) for item in revisions] or [0]) + 1
        try:
            files = _read_tree(root, enforce_limits=False)
            digest = files_digest(files)
            revision_dir = self._revision_dir(plugin_id, next_revision)
            if revision_dir.exists():
                shutil.rmtree(revision_dir, ignore_errors=True)
            _write_tree(revision_dir, files)
        except ProjectError:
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
            "requires_app": REQUIRES_APP,
            "entry_point": "entry:Plugin",
            "description": description or "",
            "author": "User",
            "provides_services": [],
            "consumes_services": [],
            "contributes": {},
            "permissions": [],
            "selftest": {},
        }
        entry_source = (
            "# -*- coding: utf-8 -*-\n"
            "from bandscope.contracts.plugin import BandScopePlugin\n\n\n"
            "class Plugin(BandScopePlugin):\n"
            "    def activate(self, ctx):\n"
            "        pass\n"
        )
        root.mkdir(parents=True, exist_ok=True)
        try:
            _atomic_write(root / "plugin.json", (json.dumps(payload, ensure_ascii=False, indent=2) + "\n").encode("utf-8"))
            _atomic_write(root / "entry.py", entry_source.encode("utf-8"))
            _atomic_write(root / "README.md", f"# {payload['name']}\n".encode("utf-8"))
        except OSError as exc:
            shutil.rmtree(root, ignore_errors=True)
            raise ProjectError("invalid", f"创建工程失败：{exc}") from exc
        self._snapshot(pid, root, summary="create", ok=True)
        return self.get(pid)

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
    def import_folder(self, source_dir: str | Path, *, plugin_id: Optional[str] = None) -> ImportResult:
        source = Path(source_dir)
        if not source.is_dir():
            raise ProjectError("not_found", f"找不到要导入的文件夹：{source}")
        self.root.mkdir(parents=True, exist_ok=True)
        staging = self.root / f".import-{uuid.uuid4().hex}"
        try:
            files = _read_tree(source, enforce_limits=True, reject_symlinks=True)
            _write_tree(staging, files)
            check = check_project_directory(staging, app_version=self.app_version, expected_plugin_id=plugin_id)
            if not check.ok or check.manifest is None:
                problems = "；".join(check.problems[:3])
                code = "invalid"
                if "reserved" in problems or "builtin." in problems:
                    code = "reserved"
                elif "legacy_api_unsupported" in problems:
                    code = "legacy_api_unsupported"
                raise ProjectError(code, f"导入的工程未通过静态检查：{problems}")
            manifest = check.manifest
            pid = plugin_id or manifest.id
            target = self.root / pid
            if target.exists():
                raise ProjectError("exists", f"目标工程已存在：{pid}（不覆盖、不改插件 ID）。")
            os.replace(staging, target)
        except BaseException:
            shutil.rmtree(staging, ignore_errors=True)
            raise
        self._snapshot(pid, target, summary="import", ok=True)
        return ImportResult(plugin_id=pid, path=target, digest=compute_tree_digest(target), manifest=manifest)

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
