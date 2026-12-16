"""把一个 BandScope 正式版发布到 MatElab 更新源。

用法：

    python scripts/release/publish_matelab.py --version 1.14.0 \
        --installer CPU=dist/BandScope-1.14.0-Windows-x64-CPU-Setup.exe \
        --installer NVIDIA=dist/BandScope-1.14.0-Windows-x64-NVIDIA-Setup.exe \
        --notes docs/release-notes.md \
        --catalog release/plugins-index.json

凭证来自命令行 --username/--password、环境变量 MATELAB_USER/MATELAB_PASSWORD，
或交互输入（密码不回显）。

前置条件（一次性手工准备）：

在 MatElab 上创建发布记录本（默认「BandScope发布」，可用 --notebook 改）。
发布脚本通过「创建空记录 + 数据更新」接口直接搭建记录结构，不需要模板。

发布内容：每个版本一条记录，标题为「BandScope vX.Y.Z」；记录含模块：
「manifest」（富文本，内容为 JSON {"version", "notes", "published_at"}）、
「安装包」（文件集，安装包经官方分片上传接口上传后以 #file{name} 引用挂入）、
「插件」（文件集，官方插件目录 plugins-index.json 与 .sig，以及目录引用的全部
.bsplugin 与 .bsplugin.sig）。客户端（MatelabReleaseClient）按此约定发现版本、
取 SHA-256 并构造下载地址；插件目录与插件包按文件名在记录里解析。

只发布插件（不带安装包，测试记录用）：--plugins-only --catalog ...
给既有记录补挂插件模块（不重传安装包）：--attach-plugins --catalog ...
只做本地校验、不联网不上传：--dry-run
"""

from __future__ import annotations

import argparse
import getpass
import hashlib
import json
import os
import sys
from datetime import datetime, timezone
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[2]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from bandscope.app_metadata import (
    APP_NAME,
    MATELAB_API_BASE,
    MATELAB_RELEASE_NOTEBOOK,
    installer_asset_name,
)
from bandscope.builtin.updates.catalog import CATALOG_FILENAME, CatalogError, parse_catalog
from bandscope.kernel.trust import (
    PURPOSE_CATALOG,
    PURPOSE_PLUGIN,
    TrustError,
    sidecar_path,
    verify_file,
)
from bandscope.builtin.updates.matelab_source import (
    MatelabCredentials,
    MatelabSession,
    upload_file,
)
from bandscope.builtin.updates.update_service import SemanticVersion

#: 记录里官方插件目录与插件包所在的文件模块名。
PLUGIN_MODULE = "插件"
INSTALLER_MODULE = "安装包"


def _resolve_credentials(args) -> MatelabCredentials:
    username = args.username or os.environ.get("MATELAB_USER", "").strip()
    password = args.password or os.environ.get("MATELAB_PASSWORD", "")
    if not username:
        username = input("MatElab 用户名（中文姓名/电子邮箱）: ").strip()
    if not password:
        password = getpass.getpass("MatElab 密码: ")
    return MatelabCredentials(username=username, password=password)


def _find_notebook(session: MatelabSession, notebook: str) -> dict:
    payload = session.api("eln_api/elns", {})
    candidates = list(payload.get("my") or ()) + list(payload.get("share") or ())
    for entry in candidates:
        if str(entry.get("showtext") or "") == notebook:
            return entry
    raise SystemExit(f"MatElab 上没有找到发布记录本「{notebook}」，请先创建。")


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with Path(path).open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _installer_path(flavor: str, installer_path: str, version: str) -> Path:
    """核对安装包文件名与版本一致；不一致直接失败，不上传。"""
    path = Path(installer_path)
    expected_name = installer_asset_name(version, flavor)
    if path.name != expected_name:
        raise SystemExit(f"{flavor} 安装包文件名应为 {expected_name}，实际为 {path.name}")
    return path


def _upload_installers(session, notebook, version, installers) -> list:
    """上传全部安装包，返回 [{'flavor', 'name', 'filename', 'size', 'hash'}]。"""
    uploaded = []
    for flavor, installer_path in installers:
        path = _installer_path(flavor, installer_path, version)
        size = path.stat().st_size
        name = f"bs-{version.lower()}-{flavor.lower()}-{os.urandom(4).hex()}"
        print(f"上传 {flavor} 安装包 {path.name}（{size / (1024 ** 2):.1f} MiB）…")

        def _progress(sent, total, _flavor=flavor):
            print(f"\r  {_flavor}: {sent / (1024 ** 2):.0f}/{total / (1024 ** 2):.0f} MiB", end="")

        result = upload_file(session, path, name=name, eln=notebook, progress=_progress)
        print()
        uploaded.append(
            {
                "flavor": flavor,
                "name": name,
                "filename": path.name,
                "size": result.get("size", size),
                "hash": result.get("hash", ""),
            }
        )
    return uploaded


def _plugin_files(catalog_path: Path, plugin_dir: Path, version: str) -> list:
    """从官方目录推导要上传的插件文件清单；本地校验不过就直接失败。

    校验内容：目录本身可解析且验签通过、声明的宿主版本与发布版本一致、目录引用的
    每个包与签名文件都在本地、每个带签名的包验签通过。
    """
    catalog_path = Path(catalog_path)
    plugin_dir = Path(plugin_dir)
    try:
        verify_file(catalog_path, purpose=PURPOSE_CATALOG)
    except (TrustError, OSError) as exc:
        raise SystemExit(f"插件目录验签失败：{exc}")
    try:
        catalog = parse_catalog(catalog_path.read_bytes())
    except (CatalogError, OSError, ValueError) as exc:
        raise SystemExit(f"插件目录无法解析：{exc}")
    if str(catalog.host_version) != str(version):
        raise SystemExit(
            f"插件目录声明的宿主版本是 {catalog.host_version}，与发布版本 {version} 不一致。"
        )

    names: list = []

    def _add(name):
        text = str(name or "")
        if text and text not in names:
            names.append(text)

    _add(CATALOG_FILENAME)
    _add(f"{CATALOG_FILENAME}.sig")
    for entry in catalog.entries:
        _add(entry.package.name)
        if entry.signature is not None:
            _add(entry.signature.name)

    paths = []
    for name in names:
        if name == CATALOG_FILENAME:
            # 目录与它的签名必须来自 --catalog 指定的位置，不能从插件目录取同名文件。
            path = catalog_path
        elif name == f"{CATALOG_FILENAME}.sig":
            path = sidecar_path(catalog_path)
        else:
            path = plugin_dir / name
        if not path.is_file():
            raise SystemExit(f"找不到插件文件：{path}")
        paths.append(path)
    for path in paths:
        if not path.name.endswith(".bsplugin") or not sidecar_path(path).is_file():
            continue
        try:
            verify_file(path, purpose=PURPOSE_PLUGIN)
        except (TrustError, OSError) as exc:
            raise SystemExit(f"{path.name} 验签失败：{exc}")
    return paths


def _upload_files(session, notebook, version, paths, *, prefix: str) -> list:
    """逐个上传插件文件并比对服务器回传摘要；不一致即失败。"""
    uploaded = []
    for index, raw_path in enumerate(paths, 1):
        path = Path(raw_path)
        size = path.stat().st_size
        name = f"bs-{version.lower()}-{prefix}-{index}-{os.urandom(4).hex()}"
        print(f"上传插件文件 {path.name}（{size / (1024 ** 2):.2f} MiB）…")
        result = upload_file(session, path, name=name, eln=notebook)
        local = _sha256(path)
        remote = str(result.get("hash") or "").strip().lower()
        if remote and remote != local:
            raise SystemExit(
                f"{path.name} 服务器回传摘要与本地不一致：{remote} != {local}"
            )
        if not remote:
            print(f"  注意：服务器未回传 {path.name} 的摘要，无法比对。")
        uploaded.append(
            {
                "name": name,
                "filename": path.name,
                "size": result.get("size", size),
                "hash": remote or local,
            }
        )
    return uploaded


def _plugin_adds(plugin_uploads) -> list:
    return [
        {
            "module": PLUGIN_MODULE,
            "data": {"file": "#file{%s}" % item["name"], "text": item["filename"]},
        }
        for item in plugin_uploads
    ]


def _create_release_record(
    session, notebook, version, notes, uploaded, *, plugin_uploads=None, uid=None
) -> None:
    """创建空记录后用数据更新接口搭结构：不依赖记录本模板。"""
    uid = uid or f"bandscope-release-{version}"
    session.api("eln_api/create", {"eln": notebook, "title": f"{APP_NAME} v{version}", "uid": uid})

    manifest = {
        "version": version,
        "notes": notes,
        "published_at": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
    }
    manifest_html = "<p>" + json.dumps(manifest, ensure_ascii=False) + "</p>"
    adds = [
        {"module": INSTALLER_MODULE, "data": {"file": "#file{%s}" % item["name"], "text": "%s 安装包" % item["flavor"]}}
        for item in uploaded
    ]
    modules = [{"name": "manifest", "type": "richtext", "data": manifest_html}]
    if uploaded:
        modules.append({"name": INSTALLER_MODULE, "type": "files"})
    if plugin_uploads:
        modules.append({"name": PLUGIN_MODULE, "type": "files"})
        adds.extend(_plugin_adds(plugin_uploads))
    session.api(
        "eln_api/update",
        {
            "eln": notebook,
            "uid": uid,
            "addModule": modules,
            "add": adds,
        },
    )
    print(f"发布记录已创建：{APP_NAME} v{version}（uid {uid}）")


def _attach_plugins(session, notebook, version, plugin_uploads, *, uid) -> None:
    """给既有记录追加「插件」模块；不创建记录，也不重传安装包。

    记录已含该模块时拒绝：重复挂载会让同一份目录在记录里出现两次。
    """
    items = session.api("eln_api/items", {"eln": notebook}).get("items") or []
    if not any(str(item.get("sn") or "") == uid for item in items):
        raise SystemExit(f"记录本「{notebook}」里没有 uid 为 {uid} 的记录。")
    exported = session.api("eln_api/export", {"uids": [{"eln": notebook, "uid": uid}]})
    for record in list(exported.get("dataset") or ()):
        for module in record.get("data") or ():
            if isinstance(module, dict) and str(module.get("name") or "") == PLUGIN_MODULE:
                raise SystemExit(
                    f"记录 {uid} 已经有「{PLUGIN_MODULE}」模块；请先在网页端删除该模块再重试。"
                )
    session.api(
        "eln_api/update",
        {
            "eln": notebook,
            "uid": uid,
            "addModule": [{"name": PLUGIN_MODULE, "type": "files"}],
            "add": _plugin_adds(plugin_uploads),
        },
    )
    print(f"已给记录 {uid} 追加「{PLUGIN_MODULE}」模块（{len(plugin_uploads)} 个文件）。")


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="发布 BandScope 正式版到 MatElab 更新源。")
    parser.add_argument("--version", required=True, help="语义版本号，如 1.14.0")
    parser.add_argument(
        "--installer",
        action="append",
        default=[],
        metavar="FLAVOR=PATH",
        help="安装包，FLAVOR 为 CPU 或 NVIDIA；可重复。",
    )
    parser.add_argument("--notes", default="", help="更新说明文本文件（可选）")
    parser.add_argument(
        "--catalog",
        default="",
        help="官方插件目录 plugins-index.json；同目录需有 .sig。",
    )
    parser.add_argument(
        "--plugin-dir",
        default="",
        help="插件包与目录所在目录（默认取 --catalog 所在目录）。",
    )
    parser.add_argument(
        "--plugins-only",
        action="store_true",
        help="只发布插件模块，不带安装包（测试记录用）。",
    )
    parser.add_argument(
        "--attach-plugins",
        action="store_true",
        help="给既有记录追加插件模块，不创建记录、不重传安装包。",
    )
    parser.add_argument("--uid", default="", help="记录 uid（默认 bandscope-release-<version>）。")
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="只做本地校验并打印将上传的清单，不联网、不上传。",
    )
    parser.add_argument("--notebook", default=MATELAB_RELEASE_NOTEBOOK)
    parser.add_argument("--base-url", default=MATELAB_API_BASE)
    parser.add_argument("--username", default="")
    parser.add_argument("--password", default="")
    args = parser.parse_args(argv)

    version = str(SemanticVersion.parse(args.version))
    installers = []
    for spec in args.installer:
        flavor, separator, path = spec.partition("=")
        if not separator or flavor.strip().upper() not in ("CPU", "NVIDIA"):
            raise SystemExit(f"--installer 需要 FLAVOR=PATH 形式（FLAVOR 为 CPU/NVIDIA）：{spec!r}")
        installers.append((flavor.strip().upper(), path))
    if args.plugins_only and installers:
        raise SystemExit("--plugins-only 不能与 --installer 同时使用。")
    if args.attach_plugins and installers:
        raise SystemExit("--attach-plugins 不重传安装包，不能与 --installer 同时使用。")
    if not installers and not args.catalog:
        raise SystemExit("至少需要提供一个 --installer，或用 --catalog 发布官方插件目录。")
    if (args.plugins_only or args.attach_plugins) and not args.catalog:
        raise SystemExit("--plugins-only / --attach-plugins 需要 --catalog。")

    for flavor, installer_path in installers:
        _installer_path(flavor, installer_path, version)

    plugin_paths: list = []
    if args.catalog:
        catalog_path = Path(args.catalog)
        plugin_dir = Path(args.plugin_dir) if args.plugin_dir else catalog_path.parent
        plugin_paths = _plugin_files(catalog_path, plugin_dir, version)

    uid = args.uid or f"bandscope-release-{version}"
    notes = ""
    if args.notes:
        notes = Path(args.notes).read_text(encoding="utf-8").strip()

    if args.dry_run:
        print(f"[dry-run] 版本 {version}；记录本「{args.notebook}」；uid {uid}")
        for flavor, installer_path in installers:
            print(f"[dry-run] 安装包 {flavor}: {Path(installer_path).name}")
        for path in plugin_paths:
            print(f"[dry-run] 插件文件: {path.name}（sha256 {_sha256(path)[:16]}…）")
        print("[dry-run] 本地校验通过，未联网、未上传。")
        return 0

    session = MatelabSession(_resolve_credentials(args), args.base_url, timeout=60, opener=None)
    session.login()
    print("MatElab 登录成功。")
    _find_notebook(session, args.notebook)
    plugin_uploads = (
        _upload_files(session, args.notebook, version, plugin_paths, prefix="plugin")
        if plugin_paths
        else []
    )
    if args.attach_plugins:
        _attach_plugins(session, args.notebook, version, plugin_uploads, uid=uid)
        return 0
    uploaded = _upload_installers(session, args.notebook, version, installers)
    _create_release_record(
        session, args.notebook, version, notes, uploaded, plugin_uploads=plugin_uploads, uid=uid
    )
    print(f"BandScope v{version} 已发布到 MatElab 记录本「{args.notebook}」。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
