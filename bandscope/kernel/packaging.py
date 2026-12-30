# -*- coding: utf-8 -*-
"""2.0 确定性 `.bsplugin` 打包、重开验包与安全提取。

- 只收白名单后缀 `.py .json .md .txt .png .svg .qss`；排除隐藏目录/缓存/字节码/
  实验数据/凭据/对话与历史；`tests/` 下只允许 `tests/selftest.json` 与
  `tests/ui_selftest.py` 两个自测白名单文件。
- 条目顺序、权限位与时间固定（1980-01-01），同一份内容重复打包得到相同 SHA-256。
- 清单必须是 2.0 协议（`manifest_version: 2`）；旧 API 1–7 由兼容判定统一返回
  `legacy_api_unsupported`。
"""
from __future__ import annotations

import fnmatch
import hashlib
import json
import os
import stat
import uuid
import zipfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

from packaging.version import InvalidVersion, Version

from bandscope.contracts.agent import ACTION_ACCESS_MIN_APP, ACTION_ACCESS_VERSION
from bandscope.contracts.errors import BandScopeError, ErrorCode
from bandscope.contracts.plugin import PluginManifestV2, PluginOrigin
from bandscope.kernel import compat as compat_module
from bandscope.kernel import manifest as manifest_module
from bandscope.kernel import projects as projects_module

PLUGIN_SUFFIX = ".bsplugin"
INCLUDED_SUFFIXES = (".py", ".json", ".md", ".txt", ".png", ".svg", ".qss")
SELFTEST_WHITELIST = ("tests/selftest.json", "tests/ui_selftest.py")

EXCLUDED_NAMES = frozenset({
    "__pycache__",
    ".git",
    ".pytest_cache",
    ".mypy_cache",
    ".local",
    ".venv",
    ".bandscope",
    ".revisions",
    "venv",
    "node_modules",
    "conversations",
    "chats",
    "history",
    "revisions",
})
PRIVATE_PATTERNS = (
    ".env",
    ".env.*",
    "*.env",
    "*.key",
    "*.pem",
    "*.p12",
    "*.pfx",
    "*.crt",
    "*.cer",
    "*.sig",
    "*.npz",
    "*.npy",
    "*.mat",
    "*.h5",
    "*.hdf5",
    "*.csv",
    "*.tsv",
    "*.tif",
    "*.tiff",
    "*.db",
    "*.sqlite",
    "*.sqlite3",
    "*.log",
    "*.tmp",
    "*.bak",
    "*.orig",
    "*.swp",
    "*~",
    "credentials*",
    "secrets*",
    "tokens*",
    "conversation*.json",
    "chat_history*.json",
    "session_history*.json",
    "*.local.json",
    "*.machine.json",
    ".bandscope-builds.json",
)
FORBIDDEN_LIBRARIES = ("numpy", "PyQt5", "vtk", "vtkmodules", "pyvista", "cupy", "torch")
MAX_ARCHIVE_BYTES = 64 * 1024 * 1024
MAX_ENTRY_COUNT = 512
ZIP_ENTRY_TIMESTAMP = (1980, 1, 1, 0, 0, 0)


class PackagingError(BandScopeError):
    """打包、重开验包或提取失败的可展示错误。"""

    def __init__(self, code: ErrorCode, message: str, *, details: Optional[Mapping[str, Any]] = None) -> None:
        super().__init__(code, message, details=details)


@dataclass(frozen=True)
class BuildResult:
    path: Path
    plugin_id: str
    name: str
    version: str
    package_sha256: str
    content_digest: str
    files: Tuple[str, ...]
    manifest: PluginManifestV2
    checksum_path: Optional[Path] = None


@dataclass(frozen=True)
class VerifiedPackage:
    path: Path
    manifest: PluginManifestV2
    files: Tuple[str, ...]
    package_sha256: str
    content_digest: str


def is_packaged_relative(relative: str) -> bool:
    """判断工程内相对路径是否进入 2.0 标准包（白名单）。"""
    text = str(relative).replace("\\", "/")
    if not text or text.startswith("/") or text.endswith("/"):
        return False
    parts = text.split("/")
    for part in parts:
        if not part or part in (".", ".."):
            return False
        if part.startswith("."):
            return False
        if part in EXCLUDED_NAMES:
            return False
    if parts[0] == "tests":
        if text not in SELFTEST_WHITELIST:
            return False
    name = parts[-1]
    lowered = name.casefold()
    if any(fnmatch.fnmatch(lowered, pattern.casefold()) for pattern in PRIVATE_PATTERNS):
        return False
    suffix = Path(name).suffix.casefold()
    if suffix not in INCLUDED_SUFFIXES:
        return False
    return True


def archive_entry_sort_key(name: str) -> str:
    return str(name).replace("/", "\\").lower()


def content_digest(files: Mapping[str, bytes]) -> str:
    return projects_module.files_digest(files)


def _canonical_manifest_without_version(data: bytes) -> bytes:
    try:
        payload = json.loads(data.decode("utf-8-sig"))
    except (UnicodeDecodeError, ValueError):
        return data
    if not isinstance(payload, dict):
        return data
    stripped = {key: value for key, value in payload.items() if key != "version"}
    return json.dumps(stripped, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")


def content_fingerprint(files: Mapping[str, bytes]) -> str:
    digest = hashlib.sha256()
    for name in sorted(files):
        data = bytes(files[name])
        if name == "plugin.json":
            data = _canonical_manifest_without_version(data)
        digest.update(name.encode("utf-8"))
        digest.update(b"\0")
        digest.update(str(len(data)).encode("ascii"))
        digest.update(b"\0")
        digest.update(data)
        digest.update(b"\0")
    return digest.hexdigest()


def bump_patch(version: str) -> str:
    text = str(version or "").strip()
    try:
        parsed = Version(text)
    except InvalidVersion as exc:
        raise PackagingError(ErrorCode.MANIFEST_INVALID, f"无法自动提升非标准版本号：{text!r}") from exc
    release = list(parsed.release)
    if not release:
        release = [0]
    while len(release) < 3:
        release.append(0)
    release[2] += 1
    return ".".join(str(part) for part in release[:3])


def _is_ignored_file(name: str) -> bool:
    if name.startswith("."):
        return True
    if name.endswith((".pyc", ".pyo", ".pyd")):
        return True
    lowered = name.casefold()
    return any(fnmatch.fnmatch(lowered, pattern.casefold()) for pattern in PRIVATE_PATTERNS)


def collect_project_files(package_dir: str | Path) -> Dict[str, bytes]:
    """读取要打包的工程文件（拒绝符号链接，执行大小/数量上限与白名单）。"""
    root = Path(package_dir)
    if not root.is_dir():
        raise PackagingError(ErrorCode.INPUT_UNAVAILABLE, f"找不到插件工程目录：{root}")
    files: Dict[str, bytes] = {}
    total = 0
    for current, dirnames, filenames in os.walk(root):
        current_path = Path(current)
        kept_dirs: List[str] = []
        for name in sorted(dirnames):
            full = current_path / name
            if name in EXCLUDED_NAMES or name.startswith("."):
                continue
            if projects_module._is_symlink_or_junction(full):
                raise PackagingError(ErrorCode.MANIFEST_INVALID, f"插件包不能包含符号链接或联接点：{full}")
            kept_dirs.append(name)
        dirnames[:] = kept_dirs
        for name in sorted(filenames):
            if _is_ignored_file(name):
                continue
            full = current_path / name
            if projects_module._is_symlink_or_junction(full):
                raise PackagingError(ErrorCode.MANIFEST_INVALID, f"插件包不能包含符号链接或联接点：{full}")
            relative = full.relative_to(root).as_posix()
            if not is_packaged_relative(relative):
                continue
            try:
                data = full.read_bytes()
            except OSError as exc:
                raise PackagingError(ErrorCode.MANIFEST_INVALID, f"无法读取文件 {relative}：{exc}") from exc
            files[relative] = data
            total += len(data)
            if len(files) > MAX_ENTRY_COUNT:
                raise PackagingError(ErrorCode.MANIFEST_INVALID, f"插件包文件数超过上限 {MAX_ENTRY_COUNT}。")
            if total > MAX_ARCHIVE_BYTES:
                raise PackagingError(ErrorCode.MANIFEST_INVALID, "插件包内容超过 64 MiB 上限。")
    return files


def select_packaged_files(files: Mapping[str, bytes]) -> Dict[str, bytes]:
    selected: Dict[str, bytes] = {}
    for relative in sorted(files, key=archive_entry_sort_key):
        if is_packaged_relative(relative):
            selected[relative] = bytes(files[relative])
    return selected


def _write_bytes_entry(archive: zipfile.ZipFile, arcname: str, data: bytes) -> None:
    info = zipfile.ZipInfo(str(arcname), date_time=ZIP_ENTRY_TIMESTAMP)
    info.compress_type = zipfile.ZIP_DEFLATED
    info.create_system = 3
    info.external_attr = 0o644 << 16
    archive.writestr(info, data)


def _resolve_archive_path(out_path: str | Path, manifest: PluginManifestV2) -> Path:
    out = Path(out_path)
    if (out.exists() and out.is_dir()) or (not out.exists() and out.suffix == ""):
        out.mkdir(parents=True, exist_ok=True)
        return out / f"BandScope-{manifest.id}-{manifest.version}{PLUGIN_SUFFIX}"
    if out.suffix.lower() != PLUGIN_SUFFIX:
        raise PackagingError(ErrorCode.UNSUPPORTED_FORMAT, f"导出文件必须以 {PLUGIN_SUFFIX} 结尾：{out}")
    out.parent.mkdir(parents=True, exist_ok=True)
    return out


def _validate_selected(manifest: PluginManifestV2, selected: Mapping[str, bytes]) -> None:
    if "plugin.json" not in selected:
        raise PackagingError(ErrorCode.MANIFEST_INVALID, "打包内容缺少 plugin.json。")
    entry_module, _symbol = manifest_module.split_entry_point(manifest)
    entry_rel = f"{entry_module.replace('.', '/')}.py"
    if entry_rel not in selected:
        raise PackagingError(ErrorCode.MANIFEST_INVALID, f"扩展包内找不到入口模块 {entry_rel}。")
    if manifest.selftest.numeric and manifest.selftest.numeric not in selected:
        raise PackagingError(
            ErrorCode.MANIFEST_INVALID,
            f"清单声明的数值自测文件未进入打包白名单：{manifest.selftest.numeric}",
        )
    if manifest.selftest.interaction and manifest.selftest.interaction not in selected:
        raise PackagingError(
            ErrorCode.MANIFEST_INVALID,
            f"清单声明的交互自测文件未进入打包白名单：{manifest.selftest.interaction}",
        )
    if manifest.selftest.numeric:
        try:
            spec = json.loads(selected[manifest.selftest.numeric].decode("utf-8-sig"))
            if not isinstance(spec, dict):
                raise ValueError("自测说明必须是对象")
            # 旧包可能只含空的占位用例。不能把占位内容当成通过自测。
            if "entry" in spec or spec.get("tests"):
                numeric = spec.get("entry", "tests/selftest.py")
                if not isinstance(numeric, str) or not numeric.endswith(".py") or numeric not in selected:
                    raise ValueError(f"包内缺少数值自测入口 {numeric!r}")
        except ValueError as exc:
            raise PackagingError(ErrorCode.MANIFEST_INVALID, f"数值自测声明无效：{exc}") from exc
    for relative in selected:
        head = relative.split("/")[0]
        stem = head.split(".")[0]
        if stem in FORBIDDEN_LIBRARIES:
            raise PackagingError(ErrorCode.MANIFEST_INVALID, f"扩展包不能自带主程序已提供的依赖：{head}。")


def _read_project_for_build(project_dir: Path, app_version: str) -> Tuple[PluginManifestV2, Dict[str, bytes]]:
    if not project_dir.is_dir():
        raise PackagingError(ErrorCode.INPUT_UNAVAILABLE, f"找不到插件工程目录：{project_dir}")
    loaded = manifest_module.load_manifest_dir(project_dir, origin=PluginOrigin.LOCAL_UNSIGNED, app_version=app_version)
    if not loaded.ok or loaded.manifest is None:
        code = ErrorCode(loaded.code)
        raise PackagingError(code, loaded.message, details={"problems": list(loaded.problems)})
    manifest = loaded.manifest
    files = collect_project_files(project_dir)
    selected = select_packaged_files(files)
    if "plugin.json" not in selected:
        selected["plugin.json"] = (project_dir / "plugin.json").read_bytes()
    if (not manifest.action_access_version and Version(app_version) >= Version(ACTION_ACCESS_MIN_APP)
            and (manifest.contributes.agent_tools or manifest.contributes.canvas_tools
                 or manifest.extensions.contributes)):
        # 旧制品按登记记录迁移。新构建不能仅凭 agent_tools 默许外部使用。
        # 只更改包内清单，保留源码原件与原来的更严格版本限制。
        payload = json.loads(selected["plugin.json"].decode("utf-8-sig"))
        payload["action_access"] = {"version": ACTION_ACCESS_VERSION, "actions": {}}
        if not compat_module.requires_app_at_least(manifest.requires_app, ACTION_ACCESS_MIN_APP):
            payload["requires_app"] = f">={ACTION_ACCESS_MIN_APP},{manifest.requires_app}"
        checked = manifest_module.validate_manifest_payload(
            payload, origin=PluginOrigin.LOCAL_UNSIGNED, app_version=app_version
        )
        if not checked.ok or checked.manifest is None:
            raise PackagingError(ErrorCode.MANIFEST_INVALID, checked.message)
        manifest = checked.manifest
        selected["plugin.json"] = (json.dumps(payload, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
    _validate_selected(manifest, selected)
    # 静态语法检查（不导入任何模块）。
    for relative, data in selected.items():
        if relative.endswith(".py"):
            try:
                compile(data.decode("utf-8-sig"), relative, "exec", dont_inherit=True)
            except (UnicodeDecodeError, SyntaxError) as exc:
                raise PackagingError(ErrorCode.MANIFEST_INVALID, f"{relative} 语法错误：{exc}") from exc
    return manifest, selected


def _write_package(archive_path: Path, selected: Mapping[str, bytes]) -> Tuple[str, str]:
    archive_path.parent.mkdir(parents=True, exist_ok=True)
    temporary = archive_path.with_name(f".{archive_path.name}.{uuid.uuid4().hex}.tmp")
    try:
        with zipfile.ZipFile(temporary, "w", zipfile.ZIP_DEFLATED) as archive:
            for relative in sorted(selected, key=archive_entry_sort_key):
                _write_bytes_entry(archive, relative, selected[relative])
        os.replace(temporary, archive_path)
    except BaseException:
        try:
            temporary.unlink(missing_ok=True)
        except OSError:
            pass
        raise
    data = archive_path.read_bytes()
    return hashlib.sha256(data).hexdigest(), content_digest(selected)


def build_package(
    project_dir: str | Path,
    out_path: str | Path,
    *,
    app_version: str = compat_module.KERNEL_APP_VERSION,
    write_checksum: bool = False,
) -> BuildResult:
    """把 2.0 工程目录打成确定性 `.bsplugin` 并重开验包。"""
    directory = Path(project_dir)
    manifest, selected = _read_project_for_build(directory, str(app_version))
    archive_path = _resolve_archive_path(out_path, manifest)
    package_sha256, digest = _write_package(archive_path, selected)
    verify_archive(
        archive_path,
        app_version=str(app_version),
        expected_files=selected,
        origin=PluginOrigin.LOCAL_UNSIGNED,
    )
    checksum_path: Optional[Path] = None
    if write_checksum:
        checksum_path = archive_path.with_suffix(archive_path.suffix + ".sha256")
        checksum_path.write_text(f"{package_sha256}  {archive_path.name}\n", encoding="utf-8")
    return BuildResult(
        path=archive_path,
        plugin_id=manifest.id,
        name=manifest.name,
        version=manifest.version,
        package_sha256=package_sha256,
        content_digest=digest,
        files=tuple(sorted(selected)),
        manifest=manifest,
        checksum_path=checksum_path,
    )


def _safe_member_name(name: str) -> str:
    text = str(name).replace("\\", "/")
    if not text or text.startswith("/") or text.endswith("/"):
        raise PackagingError(ErrorCode.MANIFEST_INVALID, f"插件包内存在非法路径：{name!r}")
    parts = text.split("/")
    for part in parts:
        if not part or part in (".", ".."):
            raise PackagingError(ErrorCode.MANIFEST_INVALID, f"插件包内存在路径穿越：{name!r}")
        if ":" in part:
            raise PackagingError(ErrorCode.MANIFEST_INVALID, f"插件包内存在非法盘符路径：{name!r}")
    return text


def read_archive_files(archive_path: str | Path) -> Dict[str, bytes]:
    """安全读取插件包内全部文件（检查数量、体积、路径穿越与字节码）。"""
    path = Path(archive_path)
    try:
        with zipfile.ZipFile(path) as archive:
            infos = archive.infolist()
            if len(infos) > MAX_ENTRY_COUNT:
                raise PackagingError(ErrorCode.MANIFEST_INVALID, f"插件包条目数超过上限 {MAX_ENTRY_COUNT}。")
            files: Dict[str, bytes] = {}
            total = 0
            for info in infos:
                if info.is_dir():
                    continue
                name = _safe_member_name(info.filename)
                mode = (info.external_attr >> 16) & 0o170000
                if mode == stat.S_IFLNK:
                    raise PackagingError(ErrorCode.MANIFEST_INVALID, f"插件包不能包含符号链接：{name}")
                if "__pycache__" in name.split("/") or name.endswith((".pyc", ".pyo")):
                    raise PackagingError(ErrorCode.MANIFEST_INVALID, f"插件包包含字节码缓存：{name}")
                if name in files:
                    raise PackagingError(ErrorCode.MANIFEST_INVALID, f"插件包存在重复条目：{name}")
                data = archive.read(info)
                total += len(data)
                if total > MAX_ARCHIVE_BYTES:
                    raise PackagingError(ErrorCode.MANIFEST_INVALID, "插件包解压总大小超过 64 MiB 上限。")
                files[name] = data
    except PackagingError:
        raise
    except (OSError, zipfile.BadZipFile, KeyError, RuntimeError) as exc:
        raise PackagingError(ErrorCode.INPUT_UNAVAILABLE, f"无法读取插件包：{exc}") from exc
    if "plugin.json" not in files:
        raise PackagingError(ErrorCode.MANIFEST_INVALID, "插件包内缺少 plugin.json。")
    return files


def _parse_archive_manifest(files: Mapping[str, bytes], *, app_version: str, origin: PluginOrigin) -> PluginManifestV2:
    try:
        payload = json.loads(files["plugin.json"].decode("utf-8-sig"))
    except (UnicodeDecodeError, ValueError) as exc:
        raise PackagingError(ErrorCode.MANIFEST_INVALID, f"插件包内的 plugin.json 无效：{exc}") from exc
    result = manifest_module.validate_manifest_payload(
        payload,
        origin=origin,
        app_version=str(app_version),
        source_dir=None,
    )
    if not result.ok or result.manifest is None:
        code = ErrorCode(result.code)
        raise PackagingError(code, result.message, details={"problems": list(result.problems)})
    return result.manifest


def inspect_package(
    archive_path: str | Path,
    *,
    app_version: str = compat_module.KERNEL_APP_VERSION,
    origin: PluginOrigin = PluginOrigin.LOCAL_UNSIGNED,
) -> PluginManifestV2:
    """只读检查插件包（不导入任何源码，不解压到磁盘）。"""
    files = read_archive_files(archive_path)
    manifest = _parse_archive_manifest(files, app_version=str(app_version), origin=origin)
    _validate_selected(manifest, files)
    for name in files:
        head = name.split("/")[0]
        stem = head.split(".")[0]
        if stem in FORBIDDEN_LIBRARIES:
            raise PackagingError(ErrorCode.MANIFEST_INVALID, f"插件包夹带了主程序已提供的依赖：{name}")
    return manifest


def verify_archive(
    archive_path: str | Path,
    *,
    app_version: str = compat_module.KERNEL_APP_VERSION,
    expected_files: Optional[Mapping[str, bytes]] = None,
    origin: PluginOrigin = PluginOrigin.LOCAL_UNSIGNED,
) -> VerifiedPackage:
    """重新打开产物核对：清单、路径安全、入口存在、自测文件与内容一致。"""
    path = Path(archive_path)
    files = read_archive_files(path)
    manifest = _parse_archive_manifest(files, app_version=str(app_version), origin=origin)
    _validate_selected(manifest, files)
    for name in files:
        head = name.split("/")[0]
        stem = head.split(".")[0]
        if stem in FORBIDDEN_LIBRARIES:
            raise PackagingError(ErrorCode.MANIFEST_INVALID, f"插件包夹带了主程序已提供的依赖：{name}")
    if expected_files is not None:
        expected = {str(name): bytes(data) for name, data in expected_files.items()}
        if set(files) != set(expected):
            missing = sorted(set(expected) - set(files))
            extra = sorted(set(files) - set(expected))
            raise PackagingError(
                ErrorCode.MANIFEST_INVALID,
                f"插件包内容与当前工程不一致（缺少 {missing or '无'}，多出 {extra or '无'}）。",
            )
        for name, data in expected.items():
            if files[name] != data:
                raise PackagingError(ErrorCode.MANIFEST_INVALID, f"插件包内容与当前工程不一致：{name}")
    try:
        raw = path.read_bytes()
    except OSError as exc:
        raise PackagingError(ErrorCode.INPUT_UNAVAILABLE, f"无法读取插件包：{exc}") from exc
    return VerifiedPackage(
        path=path,
        manifest=manifest,
        files=tuple(sorted(files)),
        package_sha256=hashlib.sha256(raw).hexdigest(),
        content_digest=content_digest(files),
    )


def extract_archive(
    archive_path: str | Path,
    destination: str | Path,
    *,
    app_version: str = compat_module.KERNEL_APP_VERSION,
    expected_files: Optional[Mapping[str, bytes]] = None,
) -> VerifiedPackage:
    """验包后安全解压到目标目录（已存在同名文件时不覆盖）。"""
    verified = verify_archive(archive_path, app_version=app_version, expected_files=expected_files)
    files = read_archive_files(archive_path)
    target_root = Path(destination)
    target_root.mkdir(parents=True, exist_ok=True)
    for relative, data in sorted(files.items()):
        target = target_root / relative
        if target.exists():
            raise PackagingError(ErrorCode.FILE_EXISTS, f"解压目标已存在文件：{relative}")
        target.parent.mkdir(parents=True, exist_ok=True)
        temporary = target.with_name(f".{target.name}.{uuid.uuid4().hex}.tmp")
        try:
            temporary.write_bytes(data)
            os.replace(temporary, target)
        except BaseException:
            try:
                temporary.unlink(missing_ok=True)
            except OSError:
                pass
            raise
    return verified
