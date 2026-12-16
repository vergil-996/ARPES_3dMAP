# -*- coding: utf-8 -*-
"""把 ``plugins/<id>`` 打成可导入的扩展包（``.bsplugin``）。

和主程序共用一个仓库、同一个 Release，但产物完全分开：

* 基础安装包（CPU / NVIDIA）**不含** ``plugins/`` 源码；
* 本脚本产出一个 ``.bsplugin`` 供两种基础安装包共用，CPU 与 GPU 版装同一个包；
* 同时写一份 ``.sha256``，与现有发布流程里安装器的校验文件保持一致。

按清单版本分流：

* ``manifest_version == 2``（2.0 协议）走内核打包链 ``bandscope.kernel.packaging``
  （确定性条目、内容摘要、重开验包、自测文件与禁止依赖校验）；宿主版本默认取
  ``bandscope.kernel.compat.KERNEL_APP_VERSION``（2.0.0），因为 2.0 清单声明
  ``requires_app: ">=2.0.0,<3.0.0"``。
* 旧 1.x 清单继续走 ``bandscope.extensions.packaging``；Wave 5 清退旧 API 后删除该分支。

用法::

    python scripts/release/build_plugin.py flat_band_opacity
    python scripts/release/build_plugin.py flat_band_opacity --output-dir release
"""
from __future__ import annotations

import argparse
import hashlib
import json
import sys
import zipfile
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from bandscope.app_metadata import APP_VERSION  # noqa: E402
from bandscope.extensions import packaging  # noqa: E402
from bandscope.extensions.api import PluginError, PluginManifest  # noqa: E402
from bandscope.extensions.compat import SUPPORTED_API_VERSIONS  # noqa: E402
from bandscope.kernel import compat as kernel_compat  # noqa: E402
from bandscope.kernel import packaging as kernel_packaging  # noqa: E402

PLUGIN_SOURCE_ROOT = REPO_ROOT / "plugins"

#: 兼容旧引用：1.x 打包规则来自共享服务，不再在这里维护第二份实现。
INCLUDED_SUFFIXES = packaging.INCLUDED_SUFFIXES
ZIP_ENTRY_TIMESTAMP = packaging.ZIP_ENTRY_TIMESTAMP
BuildError = packaging.BuildError
check_no_bundled_libraries = packaging.check_no_bundled_libraries
collect_files = packaging.collect_files
write_reproducible_entry = packaging.write_reproducible_entry

#: 2.0 清单的清单文件名（与内核静态解析器一致）。
MANIFEST_FILENAME = "plugin.json"


def _manifest_payload(package_dir: Path) -> dict:
    manifest_path = package_dir / MANIFEST_FILENAME
    if not manifest_path.is_file():
        raise BuildError(f"找不到插件清单：{manifest_path}")
    payload = json.loads(manifest_path.read_text(encoding="utf-8"))
    if not isinstance(payload, dict):
        raise BuildError(f"插件清单不是对象：{manifest_path}")
    return payload


def _is_v2_payload(payload: dict) -> bool:
    version = payload.get("manifest_version")
    return not isinstance(version, bool) and isinstance(version, int) and version >= 2


def _archive_is_v2(archive_path: Path) -> bool:
    with zipfile.ZipFile(Path(archive_path)) as handle:
        for name in handle.namelist():
            if name.split("/")[-1] != MANIFEST_FILENAME:
                continue
            try:
                payload = json.loads(handle.read(name).decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError):
                return False
            return isinstance(payload, dict) and _is_v2_payload(payload)
    return False


def build(plugin_id: str, output_dir: Path, app_version: str = "") -> Path:
    """按清单版本选择打包链；``app_version`` 留空时取对应链的默认宿主版本。"""
    package_dir = Path(PLUGIN_SOURCE_ROOT) / plugin_id
    payload = _manifest_payload(package_dir)
    directory = Path(output_dir)
    directory.mkdir(parents=True, exist_ok=True)

    if _is_v2_payload(payload):
        resolved = str(app_version or "").strip() or kernel_compat.KERNEL_APP_VERSION
        result = kernel_packaging.build_package(
            package_dir, directory, app_version=resolved, write_checksum=True
        )
        if result.plugin_id != plugin_id:
            raise BuildError(
                f"清单里的 id 是 {result.plugin_id}，与目录名 {plugin_id} 不一致。"
            )
        return result.path

    manifest = PluginManifest.from_mapping(payload)
    if manifest.plugin_id != plugin_id:
        raise BuildError(
            f"清单里的 id 是 {manifest.plugin_id}，与目录名 {plugin_id} 不一致。"
        )
    result = packaging.build_package(
        package_dir,
        directory,
        app_version=str(app_version or APP_VERSION),
        write_checksum=True,
    )
    return result.path


def verify_archive(archive_path: Path) -> None:
    """重新打开产物核对一遍；两条打包链各自使用同一套重开验包规则。"""
    path = Path(archive_path)
    if _archive_is_v2(path):
        verified = kernel_packaging.verify_archive(
            path, app_version=kernel_compat.KERNEL_APP_VERSION
        )
        plugin_id = verified.manifest.id
    else:
        manifest = packaging.verify_archive(path)
        plugin_id = manifest.plugin_id
    if plugin_id not in path.name:
        raise BuildError(f"产物文件名与清单 id 不一致：{path.name} / {plugin_id}")


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="构建 BandScope 扩展包")
    parser.add_argument("plugin_id", help="plugins/ 下的目录名，例如 flat_band_opacity")
    parser.add_argument(
        "--output-dir",
        default=str(REPO_ROOT / "release"),
        help="产物目录（默认 release/）",
    )
    parser.add_argument(
        "--app-version",
        default=None,
        help="用于核对 requires_app 的主程序版本（默认按清单版本取：2.0 清单取内核目标版本，1.x 清单取 app_metadata）",
    )
    args = parser.parse_args(argv)

    try:
        payload = _manifest_payload(Path(PLUGIN_SOURCE_ROOT) / args.plugin_id)
    except (BuildError, OSError, ValueError) as exc:
        print(f"构建失败：{exc}", file=sys.stderr)
        return 1
    is_v2 = _is_v2_payload(payload)
    app_version = str(args.app_version or "").strip() or (
        kernel_compat.KERNEL_APP_VERSION if is_v2 else APP_VERSION
    )

    # 明确记录本次构建所针对的宿主/接口组合：兼容声明只覆盖真正验证过的组合。
    if is_v2:
        apis = "、".join(str(item) for item in kernel_compat.SUPPORTED_API_VERSIONS)
    else:
        apis = "、".join(str(item) for item in sorted(SUPPORTED_API_VERSIONS))
    print(f"宿主版本 {app_version}；支持接口版本 {apis}")

    try:
        archive = build(args.plugin_id, Path(args.output_dir), app_version)
    except (BuildError, kernel_packaging.PackagingError, OSError, ValueError, PluginError) as exc:
        print(f"构建失败：{exc}", file=sys.stderr)
        return 1
    digest = hashlib.sha256(archive.read_bytes()).hexdigest()
    print(f"已生成 {archive}")
    print(f"  sha256 {digest}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
