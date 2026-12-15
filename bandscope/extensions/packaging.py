# -*- coding: utf-8 -*-
"""标准插件包装配、版本提升、导出与正式安装。

本模块从发布脚本的打包逻辑提取而来，供应用内「导出插件 / 安装」与命令行共用，
不依赖 Qt / VTK，也不在安装版里调用仓库脚本。包格式与现有 `.bsplugin` 完全一致：
ZIP 容器里放清单、Python 源码与白名单界面资源，条目顺序、权限位与时间固定，
同一份内容重复打包得到同一个摘要。

关键约定：

- 只打包白名单后缀（`.py .json .md .txt .png .svg .qss`）；隐藏文件、缓存、
  对话/历史修订目录、实验数据、凭据与本地构建记录一律排除。
- 版本规则：同一版本的已安装内容或已导出内容发生变化时，在下一次安装/导出前
  自动提升补丁版本；内容未变化时沿用原版本。提升后重新核对包内容与当前工程
  修订完全一致。
- 本地来源包不生成官方签名；如果输出路径旁有旧签名 sidecar，会被移除。
- 安装只走 `plugin_manager.install_package` 的既有事务；本模块不直接改登记表。
"""
from __future__ import annotations

import fnmatch
import hashlib
import json
import os
import tempfile
import uuid
import zipfile
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Dict, List, Mapping, Optional, Sequence, Tuple

from packaging.version import InvalidVersion, Version

from bandscope.app_metadata import APP_VERSION
from bandscope.extensions.api import (
    PluginError,
    PluginManifest,
)
from bandscope.extensions.plugin_manager import (
    FORBIDDEN_LIBRARIES,
    MAX_ARCHIVE_BYTES,
    MAX_ENTRY_COUNT,
    PLUGIN_SUFFIX,
    InstallSource,
    check_package_dependencies,
    install_package,
)
from bandscope.extensions.plugin_store import PluginStore, compute_content_digest, extension_root
from bandscope.extensions.projects import (
    BUILD_STATE_FILENAME,
    INDEX_FILENAME,
    ProjectError,
    ProjectStore,
)
from bandscope.extensions.sandbox import read_revision
from bandscope.extensions.trust import SOURCE_LOCAL, SOURCE_OFFICIAL, describe_source

#: 打进包里的文件类型白名单。README 带上，方便用户拿到包后也能看到说明。
INCLUDED_SUFFIXES = (".py", ".json", ".md", ".txt", ".png", ".svg", ".qss")

#: 不进入产物的开发期目录名。
EXCLUDED_NAMES = frozenset({
    "__pycache__",
    ".git",
    ".pytest_cache",
    ".mypy_cache",
    ".local",
    ".venv",
    ".history",
    ".bandscope",
    ".revisions",
    "venv",
    "node_modules",
    "conversations",
    "chats",
    "history",
    "revisions",
})

#: 不进入产物的私有内容文件名模式（实验数据、凭据、对话与机器本地记录）。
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
    BUILD_STATE_FILENAME,
)

#: zip 条目里写死的修改时间（DOS 时间格式下限 1980-01-01），保证产物只随内容变化。
ZIP_ENTRY_TIMESTAMP = (1980, 1, 1, 0, 0, 0)


class BuildError(PluginError):
    """打包、校验或版本调整失败的可展示错误。"""


@dataclass(frozen=True)
class PackageResult:
    """一次打包的结果。"""

    path: Path
    plugin_id: str
    name: str
    version: str
    previous_version: str
    bumped: bool
    package_sha256: str
    content_digest: str
    files: Tuple[str, ...]
    manifest: PluginManifest
    checksum_path: Optional[Path] = None


@dataclass(frozen=True)
class InstallPlan:
    """安装前展示给用户的版本与来源说明。"""

    plugin_id: str
    name: str
    declared_version: str
    version: str
    previous_version: str
    bumped: bool
    existing_version: str = ""
    existing_source: str = ""
    downgrade_required: bool = False
    manifest: Optional[PluginManifest] = None


@dataclass(frozen=True)
class InstallProjectResult:
    """通过既有安装事务写入工程版本后的结果。"""

    plugin_id: str
    name: str
    version: str
    previous_version: str
    bumped: bool
    manifest: PluginManifest
    digest: str
    package_sha256: str
    fingerprint: str
    source: dict = field(default_factory=dict)


# ---------------------------------------------------------------------------
# 基础打包工具（与 scripts/release/build_plugin.py 同一套规则）
# ---------------------------------------------------------------------------


def write_reproducible_entry(archive: zipfile.ZipFile, path: Path, arcname: str) -> None:
    """把一个文件写进归档，条目元数据固定，使产物只随内容变化。"""
    info = zipfile.ZipInfo(str(arcname), date_time=ZIP_ENTRY_TIMESTAMP)
    info.compress_type = zipfile.ZIP_DEFLATED
    # 显式按 POSIX 解释权限位，避免打包平台的差异漏进产物。
    info.create_system = 3
    info.external_attr = 0o644 << 16
    archive.writestr(info, Path(path).read_bytes())


def _write_bytes_entry(archive: zipfile.ZipFile, arcname: str, data: bytes) -> None:
    info = zipfile.ZipInfo(str(arcname), date_time=ZIP_ENTRY_TIMESTAMP)
    info.compress_type = zipfile.ZIP_DEFLATED
    info.create_system = 3
    info.external_attr = 0o644 << 16
    archive.writestr(info, data)


def _is_packaged_relative(relative: str) -> bool:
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
    name = parts[-1]
    lowered = name.casefold()
    if any(fnmatch.fnmatch(lowered, pattern.casefold()) for pattern in PRIVATE_PATTERNS):
        return False
    suffix = Path(name).suffix.casefold()
    if suffix not in INCLUDED_SUFFIXES:
        return False
    return True


def archive_entry_sort_key(name: str) -> str:
    """让归档条目顺序与历史 Windows 打包一致。

    旧打包脚本按 ``Path.rglob()`` 的结果排序，Windows 上路径比较不区分大小写、
    分隔符为反斜杠；共享打包服务改用字符串键后若按大小写敏感排序，会让同一份
    未改动的插件源码打出不同字节序的包，官方目录聚合时因 sha256 不同而拒绝。
    """
    return str(name).replace("/", "\\").lower()


def _select_packaged_files(files: Mapping[str, bytes]) -> Dict[str, bytes]:
    selected: Dict[str, bytes] = {}
    for relative in sorted(files, key=archive_entry_sort_key):
        if _is_packaged_relative(relative):
            selected[relative] = bytes(files[relative])
    return selected


def collect_files(package_dir: Path) -> List[Path]:
    """按白色单与排除规则列出要打包的文件（不读取内容）。"""
    package_dir = Path(package_dir)
    files: List[Path] = []
    for path in sorted(package_dir.rglob("*")):
        relative = path.relative_to(package_dir).as_posix()
        if path.is_symlink() or getattr(path, "is_junction", lambda: False)():
            continue
        if not path.is_file():
            continue
        if _is_packaged_relative(relative):
            files.append(path)
    return files


def check_no_bundled_libraries(package_dir: Path, files) -> None:
    """扩展包不能自带主程序已提供的依赖（与发布脚本同一检查）。"""
    package_dir = Path(package_dir)
    for path in files:
        path = Path(path)
        if path.parent == package_dir and path.stem in FORBIDDEN_LIBRARIES:
            raise BuildError(f"扩展包不能自带主程序已提供的依赖：{path.name}。")
        if path.parent.name in FORBIDDEN_LIBRARIES:
            raise BuildError(f"扩展包不能自带主程序已提供的依赖目录：{path.parent.name}。")


def content_digest(files: Mapping[str, bytes]) -> str:
    """与 `plugin_store.compute_content_digest` 相同的包内容摘要。"""
    digest = hashlib.sha256()
    for name in sorted(files):
        data = files[name]
        digest.update(name.encode("utf-8"))
        digest.update(b"\0")
        digest.update(str(len(data)).encode("ascii"))
        digest.update(b"\0")
        digest.update(data)
        digest.update(b"\0")
    return digest.hexdigest()


def _canonical_manifest_without_version(data: bytes) -> bytes:
    try:
        payload = json.loads(data.decode("utf-8-sig"))
    except (UnicodeDecodeError, ValueError):
        return data
    if not isinstance(payload, dict):
        return data
    stripped = {key: value for key, value in payload.items() if key != "version"}
    return json.dumps(
        stripped, ensure_ascii=False, sort_keys=True, separators=(",", ":")
    ).encode("utf-8")


def content_fingerprint(files: Mapping[str, bytes]) -> str:
    """打包内容指纹（插件版本号不参与），用于判断同一版本的内容是否变化。"""
    digest = hashlib.sha256()
    for name in sorted(files):
        data = files[name]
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
    """按 PEP 440 解析并提升补丁版本（1.0.0 -> 1.0.1）。"""
    text = str(version or "").strip()
    try:
        parsed = Version(text)
    except InvalidVersion as exc:
        raise BuildError(f"无法自动提升非标准版本号：{text!r}") from exc
    release = list(parsed.release)
    if not release:
        release = [0]
    while len(release) < 3:
        release.append(0)
    release[2] += 1
    return ".".join(str(part) for part in release[:3])


def _read_archive_files(archive_path: Path) -> Tuple[PluginManifest, Dict[str, bytes]]:
    path = Path(archive_path)
    try:
        with zipfile.ZipFile(path) as archive:
            files: Dict[str, bytes] = {}
            for info in archive.infolist():
                name = info.filename.replace("\\", "/")
                if name.endswith("/"):
                    continue
                files[name] = archive.read(info)
    except (OSError, zipfile.BadZipFile, KeyError, RuntimeError) as exc:
        raise BuildError(f"无法重新打开插件包：{exc}") from exc
    if "plugin.json" not in files:
        raise BuildError("插件包内缺少 plugin.json。")
    try:
        payload = json.loads(files["plugin.json"].decode("utf-8"))
        manifest = PluginManifest.from_mapping(payload)
    except (UnicodeDecodeError, ValueError) as exc:
        raise BuildError(f"插件包内的 plugin.json 无效：{exc}") from exc
    except PluginError as exc:
        raise BuildError(f"插件包内的插件清单无效：{exc}") from exc
    return manifest, files


def verify_archive(
    archive_path: Path,
    *,
    app_version: Optional[str] = None,
    expected_files: Optional[Mapping[str, bytes]] = None,
) -> PluginManifest:
    """重新打开产物核对：安装流程能解析、路径安全、入口存在且内容匹配。"""
    from bandscope.extensions.plugin_manager import inspect_archive

    path = Path(archive_path)
    try:
        manifest, _prefix = inspect_archive(path)
    except PluginError as exc:
        raise BuildError(f"插件包未通过重新打开校验：{exc}") from exc
    if app_version is not None:
        try:
            manifest.check_compatibility(str(app_version))
        except PluginError as exc:
            raise BuildError(str(exc)) from exc
    reopened_manifest, files = _read_archive_files(path)
    if reopened_manifest != manifest:
        raise BuildError("重新打开插件包得到的清单不一致。")
    entry_rel = manifest.entry_module.replace(".", "/") + ".py"
    if entry_rel not in files:
        raise BuildError(f"插件包内找不到入口模块 {entry_rel}。")
    for name in files:
        head = name.split("/")[0]
        stem = head.split(".")[0]
        if stem in FORBIDDEN_LIBRARIES:
            raise BuildError(f"插件包夹带了主程序已提供的依赖：{name}")
        if "__pycache__" in name.split("/") or name.endswith((".pyc", ".pyo")):
            raise BuildError(f"插件包包含字节码缓存：{name}")
    if expected_files is not None:
        expected = {str(name): bytes(data) for name, data in expected_files.items()}
        if set(files) != set(expected):
            missing = sorted(set(expected) - set(files))
            extra = sorted(set(files) - set(expected))
            raise BuildError(
                f"插件包内容与当前工程不一致（缺少 {missing or '无'}，多出 {extra or '无'}）。"
            )
        for name, data in expected.items():
            if files[name] != data:
                raise BuildError(f"插件包内容与当前工程不一致：{name}")
    return manifest


# ---------------------------------------------------------------------------
# 工程读取与包构建
# ---------------------------------------------------------------------------


def _read_project(
    project_dir: Path, app_version: str
) -> Tuple[PluginManifest, Dict[str, bytes], Dict[str, bytes]]:
    directory = Path(project_dir)
    if not directory.is_dir():
        raise BuildError(f"找不到插件工程目录：{directory}")
    try:
        revision, raw_files = read_revision(
            directory,
            app_version=app_version,
            max_files=MAX_ENTRY_COUNT,
            max_bytes=MAX_ARCHIVE_BYTES,
        )
    except PluginError as exc:
        raise BuildError(str(exc)) from exc
    try:
        check_package_dependencies(directory)
    except PluginError as exc:
        raise BuildError(str(exc)) from exc
    selected = _select_packaged_files(raw_files)
    manifest = revision.manifest
    if "plugin.json" not in selected:
        raise BuildError("打包内容缺少 plugin.json。")
    entry_rel = manifest.entry_module.replace(".", "/") + ".py"
    if entry_rel not in selected:
        raise BuildError(f"扩展包内找不到入口模块 {entry_rel}。")
    for relative in selected:
        head = relative.split("/")[0]
        stem = head.split(".")[0]
        if stem in FORBIDDEN_LIBRARIES:
            raise BuildError(f"扩展包不能自带主程序已提供的依赖：{head}。")
    return manifest, raw_files, selected


def _resolve_archive_path(out_path, manifest: PluginManifest) -> Path:
    out = Path(out_path)
    if out.exists() and out.is_dir() or (not out.exists() and out.suffix == ""):
        out.mkdir(parents=True, exist_ok=True)
        return out / f"BandScope-{manifest.plugin_id}-{manifest.version}{PLUGIN_SUFFIX}"
    if out.suffix.lower() != PLUGIN_SUFFIX:
        raise BuildError(f"导出文件必须以 {PLUGIN_SUFFIX} 结尾：{out}")
    out.parent.mkdir(parents=True, exist_ok=True)
    return out


def _write_package(
    archive_path: Path,
    selected: Mapping[str, bytes],
) -> Tuple[str, str]:
    archive_path = Path(archive_path)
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
    project_dir,
    out_path,
    *,
    app_version: Optional[str] = None,
    write_checksum: bool = False,
) -> PackageResult:
    """把工程目录打成标准 `.bsplugin`，并重开验包。"""
    version = str(app_version or APP_VERSION)
    manifest, _raw_files, selected = _read_project(Path(project_dir), version)
    archive_path = _resolve_archive_path(out_path, manifest)
    package_sha256, digest = _write_package(archive_path, selected)
    verify_archive(archive_path, app_version=version, expected_files=selected)
    checksum_path = None
    if write_checksum:
        checksum_path = archive_path.with_suffix(archive_path.suffix + ".sha256")
        checksum_path.write_text(
            f"{package_sha256}  {archive_path.name}\n", encoding="utf-8"
        )
    return PackageResult(
        path=archive_path,
        plugin_id=manifest.plugin_id,
        name=manifest.name,
        version=manifest.version,
        previous_version=manifest.version,
        bumped=False,
        package_sha256=package_sha256,
        content_digest=digest,
        files=tuple(sorted(selected)),
        manifest=manifest,
        checksum_path=checksum_path,
    )


# ---------------------------------------------------------------------------
# 版本历史与提升
# ---------------------------------------------------------------------------


def _managed_store(project_dir: Path, store: Optional[ProjectStore]) -> Optional[ProjectStore]:
    target = Path(project_dir).resolve()
    if store is not None:
        try:
            if target.parent == Path(store.root).resolve() and target.is_dir():
                return store
        except OSError:
            return None
        return None
    try:
        if (target.parent / INDEX_FILENAME).is_file() and target.is_dir():
            return ProjectStore(root=target.parent)
    except OSError:
        return None
    return None


def _read_sidecar_state(project_dir: Path) -> dict:
    path = Path(project_dir) / BUILD_STATE_FILENAME
    default = {"version": 1, "exports": {}, "installs": {}, "installed": None}
    if not path.is_file():
        return default
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return default
    if not isinstance(payload, dict):
        return default
    exports = payload.get("exports") if isinstance(payload.get("exports"), dict) else {}
    installs = payload.get("installs") if isinstance(payload.get("installs"), dict) else {}
    installed = payload.get("installed") if isinstance(payload.get("installed"), dict) else None
    return {
        "version": 1,
        "exports": {str(k): str(v) for k, v in exports.items()},
        "installs": {str(k): dict(v) for k, v in installs.items() if isinstance(v, dict)},
        "installed": dict(installed) if installed else None,
    }


def _write_sidecar_state(project_dir: Path, payload: dict) -> None:
    path = Path(project_dir) / BUILD_STATE_FILENAME
    data = (json.dumps(payload, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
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


def _history(project_dir: Path, store: Optional[ProjectStore], plugin_id: str) -> dict:
    if store is not None:
        return store.build_history(plugin_id)
    return _read_sidecar_state(project_dir)


def _record_export_history(
    project_dir: Path,
    store: Optional[ProjectStore],
    plugin_id: str,
    version: str,
    fingerprint: str,
) -> None:
    if store is not None:
        store.record_export(plugin_id, version=version, fingerprint=fingerprint)
        return
    state = _read_sidecar_state(project_dir)
    state["exports"][str(version)] = str(fingerprint)
    _write_sidecar_state(project_dir, state)


def _record_install_history(
    project_dir: Path,
    store: Optional[ProjectStore],
    plugin_id: str,
    *,
    version: str,
    digest: str,
    package_sha256: str,
    fingerprint: str,
) -> None:
    if store is not None:
        store.record_install(
            plugin_id,
            version=version,
            digest=digest,
            package_sha256=package_sha256,
            fingerprint=fingerprint,
        )
        return
    state = _read_sidecar_state(project_dir)
    record = {
        "version": str(version),
        "digest": str(digest),
        "package_sha256": str(package_sha256),
        "fingerprint": str(fingerprint),
    }
    state["installs"][str(version)] = dict(record)
    state["installed"] = dict(record)
    _write_sidecar_state(project_dir, state)


def _directory_fingerprint(directory: Path) -> Optional[str]:
    directory = Path(directory)
    if not directory.is_dir():
        return None
    files: Dict[str, bytes] = {}
    for path in directory.rglob("*"):
        if not path.is_file():
            continue
        relative = path.relative_to(directory).as_posix()
        parts = relative.split("/")
        if "__pycache__" in parts or relative.endswith((".pyc", ".pyo")):
            continue
        try:
            files[relative] = path.read_bytes()
        except OSError:
            return None
    return content_fingerprint(files)


def _known_fingerprints(
    version: str,
    *,
    plugin_id: str,
    history: Mapping,
    extension_root_path: Path,
    out_path: Optional[Path] = None,
) -> set:
    known = set()
    exports = history.get("exports") if isinstance(history, Mapping) else {}
    if isinstance(exports, Mapping) and str(version) in exports:
        value = exports.get(str(version))
        if value:
            known.add(str(value))
    installs = history.get("installs") if isinstance(history, Mapping) else {}
    if isinstance(installs, Mapping):
        record = installs.get(str(version))
        if isinstance(record, Mapping) and record.get("fingerprint"):
            known.add(str(record.get("fingerprint")))
    try:
        state = PluginStore(Path(extension_root_path)).read_state()
    except Exception:
        state = None
    if state is not None and not state.error:
        entry = state.entries.get(plugin_id)
        if entry is not None and entry.valid and entry.desired is not None:
            if entry.desired.version == str(version):
                fingerprint = _directory_fingerprint(
                    Path(extension_root_path) / entry.desired.path
                )
                if fingerprint:
                    known.add(fingerprint)
    if out_path is not None:
        archive = Path(out_path)
        if archive.is_file():
            try:
                manifest, files = _read_archive_files(archive)
            except BuildError:
                manifest, files = None, {}
            if manifest is not None and manifest.plugin_id == plugin_id and manifest.version == str(version):
                known.add(content_fingerprint(files))
    return known


@dataclass(frozen=True)
class _VersionPlan:
    manifest: PluginManifest
    selected: Dict[str, bytes]
    fingerprint: str
    declared_version: str
    version: str
    bumped: bool


def _plan_version(
    project_dir: Path,
    app_version: str,
    *,
    store: Optional[ProjectStore],
    extension_root_path: Path,
    out_path: Optional[Path] = None,
) -> _VersionPlan:
    manifest, _raw, selected = _read_project(project_dir, app_version)
    fingerprint = content_fingerprint(selected)
    history = _history(project_dir, store, manifest.plugin_id)
    declared = manifest.version
    known = _known_fingerprints(
        declared,
        plugin_id=manifest.plugin_id,
        history=history,
        extension_root_path=extension_root_path,
        out_path=out_path,
    )
    if not known or fingerprint in known:
        return _VersionPlan(manifest, selected, fingerprint, declared, declared, False)
    candidate = bump_patch(declared)
    for _attempt in range(100):
        known_candidate = _known_fingerprints(
            candidate,
            plugin_id=manifest.plugin_id,
            history=history,
            extension_root_path=extension_root_path,
            out_path=out_path,
        )
        if not known_candidate or known_candidate == {fingerprint}:
            return _VersionPlan(manifest, selected, fingerprint, declared, candidate, True)
        candidate = bump_patch(candidate)
    raise BuildError("无法为重命名内容找到可用的补丁版本号。")


def _atomic_write_bytes(path: Path, data: bytes) -> None:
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


def _apply_version_bump(
    project_dir: Path,
    app_version: str,
    plan: _VersionPlan,
    store: Optional[ProjectStore],
) -> Tuple[PluginManifest, Dict[str, bytes]]:
    if not plan.bumped:
        return plan.manifest, plan.selected
    manifest_path = Path(project_dir) / "plugin.json"
    try:
        payload = json.loads(manifest_path.read_text(encoding="utf-8-sig"))
    except (OSError, UnicodeDecodeError, ValueError) as exc:
        raise BuildError(f"无法读取 plugin.json 以提升版本：{exc}") from exc
    if not isinstance(payload, dict):
        raise BuildError("plugin.json 顶层必须是对象。")
    payload["version"] = plan.version
    text = json.dumps(payload, ensure_ascii=False, indent=2) + "\n"
    if store is not None:
        try:
            baseline = store.digest(plan.manifest.plugin_id, "plugin.json")
            store.write(plan.manifest.plugin_id, "plugin.json", text, baseline=baseline)
        except ProjectError as exc:
            raise BuildError(f"提升版本时写入工程失败：{exc}") from exc
    else:
        try:
            _atomic_write_bytes(manifest_path, text.encode("utf-8"))
        except OSError as exc:
            raise BuildError(f"提升版本时写入 plugin.json 失败：{exc}") from exc
    new_manifest, _raw, selected = _read_project(project_dir, app_version)
    if new_manifest.version != plan.version or new_manifest.plugin_id != plan.manifest.plugin_id:
        raise BuildError("版本提升后插件清单与预期不一致。")
    if content_fingerprint(selected) != plan.fingerprint:
        raise BuildError("版本提升后打包内容与当前工程修订不一致；已停止导出/安装。")
    return new_manifest, selected


def _verify_against_project(
    archive_path: Path, project_dir: Path, app_version: str
) -> Tuple[PluginManifest, Dict[str, bytes]]:
    manifest, _raw, selected = _read_project(project_dir, app_version)
    reopened = verify_archive(
        archive_path, app_version=app_version, expected_files=selected
    )
    if reopened != manifest:
        raise BuildError("版本调整后插件包内容与当前工程修订不一致。")
    return manifest, selected


def _remove_stale_signature(archive_path: Path) -> None:
    sidecar = Path(str(archive_path) + ".sig")
    try:
        sidecar.unlink(missing_ok=True)
    except OSError:
        pass


# ---------------------------------------------------------------------------
# 导出
# ---------------------------------------------------------------------------


def export_project(
    project_dir,
    out_path,
    *,
    app_version: Optional[str] = None,
    store: Optional[ProjectStore] = None,
) -> PackageResult:
    """导出一个可分发的标准 `.bsplugin`；必要时自动提升补丁版本并重核内容。"""
    version = str(app_version or APP_VERSION)
    directory = Path(project_dir)
    managed = _managed_store(directory, store)
    manifest, _raw, selected = _read_project(directory, version)
    extension_root_path = (
        managed.extension_root if managed is not None else extension_root()
    )
    history = _history(directory, managed, manifest.plugin_id)
    archive_candidate = _resolve_archive_path(out_path, manifest)
    plan = _plan_version(
        directory,
        version,
        store=managed,
        extension_root_path=extension_root_path,
        out_path=archive_candidate,
    )
    current_manifest, current_selected = _apply_version_bump(
        directory, version, plan, managed
    )
    result = build_package(directory, out_path, app_version=version, write_checksum=False)
    final_manifest, verified_selected = _verify_against_project(
        result.path, directory, version
    )
    if final_manifest.version != plan.version:
        raise BuildError("导出包版本与当前工程修订不一致。")
    _remove_stale_signature(result.path)
    _record_export_history(
        directory, managed, final_manifest.plugin_id, plan.version, plan.fingerprint
    )
    return replace(
        result,
        plugin_id=final_manifest.plugin_id,
        name=final_manifest.name,
        version=plan.version,
        previous_version=plan.declared_version,
        bumped=bool(plan.bumped),
        content_digest=content_digest(verified_selected),
        files=tuple(sorted(verified_selected)),
        manifest=final_manifest,
    )


# ---------------------------------------------------------------------------
# 安装（用户主动触发，走既有安装事务）
# ---------------------------------------------------------------------------


def _sync_sandbox_trial_record(manager, plugin_id: str) -> None:
    """安装完成后把试用记录接回正式通道，同时保留当前运行中的试用实例。

    记录从此代表一个已安装插件（插件管理「已安装」可见、可按来源关联源码），
    但当前窗口继续挂载原来的试用实例，直到结束试用时才恢复登记表里的安装版。
    """
    record = manager.record(plugin_id)
    if record is None:
        return
    try:
        state = PluginStore(Path(manager.root)).read_state()
    except Exception:
        return
    if state.error:
        return
    entry = state.entries.get(plugin_id)
    if entry is None or not entry.valid or entry.desired is None:
        return
    record.origin = "installed"
    record.version = entry.desired.version
    record.path = entry.desired.path
    record.digest = entry.desired.digest
    record.enabled = entry.desired_enabled
    record.pending_removal = entry.pending_uninstall
    record.restore_pending = entry.restore_requested
    record.failed_candidate = None
    record.last_operation_error = ""
    record.source = dict(entry.source or {})


def install_project(
    project_dir,
    *,
    manager,
    app_version: Optional[str] = None,
    store: Optional[ProjectStore] = None,
    source: Optional[InstallSource] = None,
    allow_downgrade: bool = False,
    confirm=None,
) -> InstallProjectResult:
    """把当前确认的工程版本打包并写入正式插件登记表。"""
    if manager is None:
        raise BuildError("安装需要插件管理器。")
    registry_error = getattr(manager, "registry_error", "")
    if registry_error:
        raise BuildError(f"插件登记表异常，当前不能安装：{registry_error}")
    version = str(app_version or getattr(manager, "app_version", APP_VERSION) or APP_VERSION)
    directory = Path(project_dir)
    managed = _managed_store(directory, store)
    manifest, _raw, selected = _read_project(directory, version)
    extension_root_path = Path(manager.root)
    state = PluginStore(extension_root_path).read_state()
    existing_entry = None if state.error else state.entries.get(manifest.plugin_id)
    existing_version = ""
    existing_source = ""
    existing_official = False
    if existing_entry is not None and existing_entry.valid and existing_entry.desired is not None:
        existing_version = existing_entry.desired.version
        existing_source = describe_source(existing_entry.source)
        existing_official = bool(
            existing_entry.source.get("kind") == SOURCE_OFFICIAL
            and existing_entry.source.get("verified")
        )
    if existing_official and not allow_downgrade:
        raise BuildError(
            f"已安装的「{manifest.plugin_id}」是官方已验证来源，"
            "替换为未验证来源需要用户明确确认。"
        )
    history = _history(directory, managed, manifest.plugin_id)
    plan = _plan_version(
        directory,
        version,
        store=managed,
        extension_root_path=extension_root_path,
        out_path=None,
    )
    install_plan = InstallPlan(
        plugin_id=manifest.plugin_id,
        name=manifest.name,
        declared_version=plan.declared_version,
        version=plan.version,
        previous_version=plan.declared_version if plan.bumped else plan.version,
        bumped=plan.bumped,
        existing_version=existing_version,
        existing_source=existing_source,
        downgrade_required=existing_official,
        manifest=plan.manifest,
    )
    if confirm is not None:
        if confirm(install_plan) is not True:
            raise ProjectError("cancelled", "已取消安装。")
    current_manifest, _selected = _apply_version_bump(directory, version, plan, managed)
    request = source
    if request is None:
        request = InstallSource(
            kind=SOURCE_LOCAL,
            accepted_unverified=True,
            accepted_downgrade=bool(allow_downgrade),
        )
    with tempfile.TemporaryDirectory(prefix="bandscope-install-") as temporary_dir:
        package = build_package(
            directory, Path(temporary_dir), app_version=version, write_checksum=False
        )
        final_manifest, verified_files = _verify_against_project(
            package.path, directory, version
        )
        if final_manifest.version != plan.version:
            raise BuildError("安装包版本与当前工程修订不一致。")
        before = manager.record(final_manifest.plugin_id)
        is_sandbox_record = bool(
            before is not None and getattr(before, "origin", "") == "sandbox"
        )
        if is_sandbox_record:
            outcome = install_package(
                package.path,
                app_version=version,
                root=extension_root_path,
                source=request,
            )
            installed_digest = outcome.digest
            installed_manifest = outcome.manifest
            _sync_sandbox_trial_record(manager, final_manifest.plugin_id)
        else:
            installed_manifest = manager.install(package.path, source=request)
            record_after = manager.record(final_manifest.plugin_id)
            installed_digest = (
                getattr(record_after, "digest", "") or package.content_digest
            )
        package_sha256 = package.package_sha256
    record = manager.record(final_manifest.plugin_id)
    source_info = dict(getattr(record, "source", {}) or {})
    _record_install_history(
        directory,
        managed,
        final_manifest.plugin_id,
        version=plan.version,
        digest=installed_digest,
        package_sha256=package_sha256,
        fingerprint=plan.fingerprint,
    )
    return InstallProjectResult(
        plugin_id=final_manifest.plugin_id,
        name=final_manifest.name,
        version=plan.version,
        previous_version=plan.declared_version if plan.bumped else plan.version,
        bumped=bool(plan.bumped),
        manifest=final_manifest,
        digest=str(installed_digest),
        package_sha256=package_sha256,
        fingerprint=plan.fingerprint,
        source=source_info,
    )
