"""可信开发目录的源码修订。仅隔离文件和模块，Python 仍在宿主进程运行。"""
from __future__ import annotations

from dataclasses import dataclass
import hashlib
import json
from pathlib import Path

from bandscope.extensions.api import PluginError, PluginManifest


class TrustDeclined(PluginError):
    """用户没有同意运行该修订。"""


@dataclass(frozen=True)
class SourceRevision:
    directory: Path
    manifest: PluginManifest
    digest: str


def read_revision(directory, *, app_version, max_files, max_bytes):
    """一次读取同时产生清单、修订号与可供导入的字节，忽略陈旧的 Python 缓存。"""
    try:
        root = Path(directory).resolve(strict=True)
        if not root.is_dir() or not (root / "plugin.json").is_file():
            raise PluginError("请选中包含 plugin.json 的插件目录。")
        files = {}
        remaining = max_bytes
        pending = [root]
        while pending:
            for path in pending.pop().iterdir():
                if path.name in {"__pycache__", ".git"} or path.suffix in {".pyc", ".pyo"}:
                    continue
                if path.is_symlink() or getattr(path, "is_junction", lambda: False)():
                    raise PluginError(f"开发目录不能包含符号链接或联接点：{path.name}")
                if path.is_dir():
                    pending.append(path)
                    continue
                if not path.is_file():
                    raise PluginError(f"无法读取非常规文件：{path.name}")
                if len(files) >= max_files or path.stat().st_size > remaining:
                    raise PluginError("开发目录超过插件包的文件数或大小限制。")
                with path.open("rb") as stream:
                    data = stream.read(remaining + 1)
                remaining -= len(data)
                if remaining < 0:
                    raise PluginError("开发目录超过插件包的大小限制。")
                files[path.relative_to(root).as_posix()] = data
        payload = json.loads(files["plugin.json"].decode("utf-8-sig"))
        if not isinstance(payload, dict):
            raise PluginError("plugin.json 必须是 JSON 对象。")
        manifest = PluginManifest.from_mapping(payload)
        manifest.check_compatibility(app_version)
        parts = manifest.entry_module.split(".")
        entry = "/".join(parts) + ".py"
        if not all(item.isidentifier() for item in parts) or entry not in files:
            raise PluginError(f"找不到有效的插件入口文件：{entry}")
        compile(files[entry], entry, "exec", dont_inherit=True)
        digest = hashlib.sha256()
        for name, data in sorted(files.items()):
            digest.update(name.encode("utf-8") + b"\0" + str(len(data)).encode("ascii") + b"\0")
            digest.update(data)
        return SourceRevision(root, manifest, digest.hexdigest()), files
    except PluginError:
        raise
    except Exception as exc:
        raise PluginError(f"检查开发目录失败：{type(exc).__name__}: {exc}") from exc
