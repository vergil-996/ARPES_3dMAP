# -*- coding: utf-8 -*-
"""把 ``plugins/<id>`` 打成可导入的扩展包（``.bsplugin``）。

和主程序共用一个仓库、同一个 Release，但产物完全分开：

* 基础安装包（CPU / NVIDIA）**不含** ``plugins/`` 源码；
* 本脚本产出一个 ``.bsplugin`` 供两种基础安装包共用，CPU 与 GPU 版装同一个包；
* 同时写一份 ``.sha256``，与现有发布流程里安装器的校验文件保持一致。

包内容、版本、白名单、固定条目时间与重开验包统一由
``bandscope.extensions.packaging`` 实现，应用内导出与命令行共用同一套规则。

用法::

    python scripts/release/build_plugin.py flat_band_opacity
    python scripts/release/build_plugin.py flat_band_opacity --output-dir release
"""
from __future__ import annotations

import argparse
import hashlib
import json
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from bandscope.app_metadata import APP_VERSION  # noqa: E402
from bandscope.extensions import packaging  # noqa: E402
from bandscope.extensions.api import PluginError, PluginManifest  # noqa: E402
from bandscope.extensions.compat import SUPPORTED_API_VERSIONS  # noqa: E402

PLUGIN_SOURCE_ROOT = REPO_ROOT / "plugins"

#: 兼容旧引用：打包规则来自共享服务，不再在这里维护第二份实现。
INCLUDED_SUFFIXES = packaging.INCLUDED_SUFFIXES
ZIP_ENTRY_TIMESTAMP = packaging.ZIP_ENTRY_TIMESTAMP
BuildError = packaging.BuildError
check_no_bundled_libraries = packaging.check_no_bundled_libraries
collect_files = packaging.collect_files
write_reproducible_entry = packaging.write_reproducible_entry


def build(plugin_id: str, output_dir: Path, app_version: str) -> Path:
    package_dir = Path(PLUGIN_SOURCE_ROOT) / plugin_id
    manifest_path = package_dir / "plugin.json"
    if not manifest_path.is_file():
        raise BuildError(f"找不到插件清单：{manifest_path}")

    payload = json.loads(manifest_path.read_text(encoding="utf-8"))
    manifest = PluginManifest.from_mapping(payload)
    if manifest.plugin_id != plugin_id:
        raise BuildError(
            f"清单里的 id 是 {manifest.plugin_id}，与目录名 {plugin_id} 不一致。"
        )

    directory = Path(output_dir)
    directory.mkdir(parents=True, exist_ok=True)
    result = packaging.build_package(
        package_dir, directory, app_version=app_version, write_checksum=True
    )
    return result.path


def verify_archive(archive_path: Path) -> None:
    """重新打开产物核对一遍；与共享打包服务使用同一套重开验包规则。"""
    manifest = packaging.verify_archive(Path(archive_path))
    if manifest.plugin_id not in Path(archive_path).name:
        raise BuildError(
            f"产物文件名与清单 id 不一致：{Path(archive_path).name} / {manifest.plugin_id}"
        )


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
        default=APP_VERSION,
        help="用于核对 requires_app 的主程序版本（默认取 app_metadata）",
    )
    args = parser.parse_args(argv)

    # 明确记录本次构建所针对的宿主/接口组合：兼容声明只覆盖真正验证过的组合。
    apis = "、".join(str(item) for item in sorted(SUPPORTED_API_VERSIONS))
    print(f"宿主版本 {args.app_version}；支持接口版本 {apis}")

    try:
        archive = build(args.plugin_id, Path(args.output_dir), args.app_version)
    except (BuildError, OSError, ValueError, PluginError) as exc:
        print(f"构建失败：{exc}", file=sys.stderr)
        return 1
    digest = hashlib.sha256(archive.read_bytes()).hexdigest()
    print(f"已生成 {archive}")
    print(f"  sha256 {digest}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
