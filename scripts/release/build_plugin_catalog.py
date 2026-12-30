# -*- coding: utf-8 -*-
"""生成官方插件目录 ``plugins-index.json``（阶段 E）。

目录跟着主程序 Release 一起发布，记录每个插件版本对应的**不可变** Release 资源
地址、大小与 SHA-256。用 ``--merge`` 核对上一版签名目录：同一 id/version 一旦发布就
不能换成不同内容，脚本会直接拒绝。

用法::

    # 先打包并签名，再生成目录（目录本身由 sign_plugin.py --purpose catalog 签名）
    python scripts/release/build_plugin_catalog.py \\
        --tag v2.0.0 --output release/plugins-index.json \\
        release/BandScope-flat_band_opacity-2.0.0.bsplugin

    # 验签上一版目录并检查版本，只列本次资产
    python scripts/release/build_plugin_catalog.py --tag v2.0.0 \\
        --merge previous/plugins-index.json --output release/plugins-index.json release/*.bsplugin
"""
from __future__ import annotations

import argparse
import hashlib
import json
import sys
from datetime import datetime, timezone
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from bandscope.app_metadata import APP_VERSION, GITHUB_REPOSITORY_SLUG  # noqa: E402
from bandscope.builtin.updates.catalog import (  # noqa: E402
    CATALOG_SCHEMA,
    MAX_PLUGIN_PACKAGE_BYTES,
    CatalogError,
    compare_versions,
    load_catalog,
    normalize_api_version,
    parse_catalog,
)
from bandscope.kernel import compat as kernel_compat  # noqa: E402
from bandscope.kernel.compat import SUPPORTED_API_VERSIONS  # noqa: E402
from bandscope.kernel.packaging import inspect_package, read_archive_files  # noqa: E402
from bandscope.kernel.trust import (  # noqa: E402
    PURPOSE_PLUGIN,
    TRUSTED_PLUGIN_KEYS,
    TrustError,
    sidecar_path,
    verify_file,
)


class CatalogBuildError(Exception):
    pass


def asset_url(tag: str, name: str) -> str:
    return f"https://github.com/{GITHUB_REPOSITORY_SLUG}/releases/download/{tag}/{name}"


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _localized_metadata(package: Path) -> dict:
    """Extract display fields from the verified archive, without loading plugin code."""
    files = read_archive_files(package)
    if not any(path.startswith("i18n/") for path in files):
        return {}  # Existing packages may have no translation files.
    entries = {}
    keys = None
    for locale in ("zh", "en", "de"):
        path = f"i18n/{locale}.json"
        try:
            messages = json.loads(files[path].decode("utf-8-sig"))
            if (not isinstance(messages, dict)
                    or not all(isinstance(text, str) and text.strip() for text in messages.values())):
                raise ValueError("译文必须是非空字符串")
            if keys is not None and messages.keys() != keys:
                raise ValueError("译文键与中文词典不一致")
            keys = messages.keys()
            entries[locale] = {"name": messages["plugin.name"], "notes": messages["plugin.description"]}
        except (KeyError, ValueError, RecursionError) as exc:
            raise CatalogBuildError(f"{package.name} 的 {path} 无效：{exc}") from exc
    return entries


def entry_from_package(package: Path, tag: str, *, require_signature: bool) -> dict:
    package = Path(package)
    if not package.is_file():
        raise CatalogBuildError(f"找不到插件包：{package}")
    if package.stat().st_size > MAX_PLUGIN_PACKAGE_BYTES:
        raise CatalogBuildError(f"插件包超出大小上限：{package.name}")

    signature_file = sidecar_path(package)
    if require_signature:
        if not signature_file.is_file():
            raise CatalogBuildError(
                f"{package.name} 没有签名文件；正式目录不允许未签名包。"
            )
        try:
            verify_file(package, purpose=PURPOSE_PLUGIN)
        except TrustError as exc:
            raise CatalogBuildError(f"{package.name} 验签失败：{exc}") from exc
    elif not signature_file.is_file():
        raise CatalogBuildError(f"{package.name} 没有签名文件，无法作为官方包发布。")

    try:
        manifest = inspect_package(package, app_version=kernel_compat.KERNEL_APP_VERSION)
    except Exception as exc:  # 清单/包结构问题统一转成构建错误
        raise CatalogBuildError(f"{package.name} 无法解析：{exc}") from exc
    if package.name != f"BandScope-{manifest.id}-{manifest.version}.bsplugin":
        raise CatalogBuildError(
            f"产物文件名与清单 id 不一致：{package.name} / {manifest.id}"
        )

    localized = _localized_metadata(package)
    return {
        "id": manifest.id,
        "name": manifest.name,
        **({"localized": localized} if localized else {}),
        "version": manifest.version,
        "requires_app": manifest.requires_app,
        "api_version": normalize_api_version(manifest.api_version),
        "notes": manifest.description,
        "package": {
            "name": package.name,
            "url": asset_url(tag, package.name),
            "size": package.stat().st_size,
            "sha256": _sha256(package),
        },
        "signature": {
            "name": signature_file.name,
            "url": asset_url(tag, signature_file.name),
            "size": signature_file.stat().st_size,
            "sha256": _sha256(signature_file),
        },
    }


def check_history(entries, previous):
    """历史目录只用于验签后的防回退和不可变性检查，旧资源仍留在原 Release。"""
    current = {item["id"]: item for item in entries}
    if len(current) != len(entries):
        raise CatalogBuildError("每个插件只能发布一个版本。")
    for old in previous:
        item = current.get(old.plugin_id)
        if item is None:
            continue
        delta = compare_versions(item["version"], old.version)
        if delta < 0:
            raise CatalogBuildError(f"{old.plugin_id} 不能降级到 {item['version']}。")
        if delta == 0 and item["package"]["sha256"] != old.package.sha256:
            raise CatalogBuildError(f"{old.plugin_id} {old.version} 内容不同，请提升插件版本。")


def build(
    packages,
    *,
    tag: str,
    output: Path,
    merge=None,
    host_version: str = APP_VERSION,
    revision: int = 0,
) -> Path:
    entries = [
        entry_from_package(Path(package), tag, require_signature=True)
        for package in packages
    ]
    previous = load_catalog(merge) if merge is not None else None
    check_history(entries, previous.entries if previous else ())
    last_revision = previous.revision if previous else 0
    revision = revision or last_revision + 1
    if revision <= last_revision:
        raise CatalogBuildError(f"目录修订号必须大于 {last_revision}。")
    entries.sort(key=lambda item: (item["id"], item["version"]))

    if not TRUSTED_PLUGIN_KEYS:
        # 目录里会写进官方包，但宿主还没有内置公钥：用户装上去一定验不过。
        raise CatalogBuildError(
            "宿主没有内置任何官方公钥，生成的目录在客户端无法验证；"
            "请先按 docs 配置 TRUSTED_PLUGIN_KEYS。"
        )

    payload = {
        "schema": CATALOG_SCHEMA,
        "revision": int(revision),
        "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "host": {
            "app_version": str(host_version),
            "api_versions": [normalize_api_version(item) for item in SUPPORTED_API_VERSIONS],
        },
        "plugins": entries,
    }
    # 自己生成的目录也要过一遍解析：结构错误在这里失败，而不是发到用户机器上才炸。
    parse_catalog(json.dumps(payload, ensure_ascii=False))
    output = Path(output)
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    return output


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="生成官方插件目录")
    parser.add_argument("packages", nargs="+", help="已签名的 .bsplugin 文件")
    parser.add_argument("--tag", required=True, help="本次 Release 的 tag，例如 v2.0.0")
    parser.add_argument("--output", required=True, help="输出 plugins-index.json 的路径")
    parser.add_argument("--merge", default=None, help="上一版 plugins-index.json，用于验签、核对版本并递增修订号")
    parser.add_argument("--host-version", default=APP_VERSION, help="目录声明的目标宿主版本")
    parser.add_argument(
        "--revision",
        type=int,
        default=0,
        help="目录修订号；缺省时在合并的历史修订号上 +1",
    )
    args = parser.parse_args(argv)

    try:
        output = build(
            args.packages,
            tag=args.tag,
            output=Path(args.output),
            merge=args.merge,
            host_version=args.host_version,
            revision=args.revision,
        )
    except (CatalogError, CatalogBuildError, OSError, ValueError) as exc:
        print(f"目录生成失败：{exc}", file=sys.stderr)
        return 1
    print(f"已生成 {output}（修订号 {_revision_of(output)}，共 {_entry_count(output)} 条记录）")
    print("下一步：python scripts/release/sign_plugin.py "
          f"{output} --purpose catalog")
    return 0


def _revision_of(path: Path) -> int:
    """已写出目录的生效修订号（缺省或解析失败时按 0 报告）。"""
    try:
        return int(json.loads(Path(path).read_text(encoding="utf-8")).get("revision", 0))
    except (OSError, ValueError, TypeError):
        return 0


def _entry_count(path: Path) -> int:
    try:
        return len(json.loads(Path(path).read_text(encoding="utf-8")).get("plugins", []))
    except (OSError, ValueError):
        return 0


if __name__ == "__main__":
    raise SystemExit(main())
