"""Read-only post-publish verification of the MatElab release record.

2026-10-20 起按协作约定，MatElab 上传完成、发布记录创建成功即视为发出，**不再要求**
本脚本的回传下载复验；保留此脚本用于排查网络/内容问题或按需抽查。

步骤：
1. check：从上一个补丁版本检查更新，两个 flavor 都应发现当前版本，且文件名/大小/SHA-256 与 CI 发布值一致；
2. download-cpu：CPU 安装包经客户端 download_installer 完整下载并校验；
3. sample-nvidia：NVIDIA 安装包做头/中/尾三段 4 MiB 区间抽检，与 CI 版逐字节一致；
4. plugins：只读核对记录里官方插件目录与插件包的文件名、大小、SHA-256；
5. download-plugin：经 CatalogClient 完整下载一个插件包并验签（插件链路首次发布时执行一次）。

用法：python scripts/validation/verify_matelab_release.py {check|download-cpu|sample-nvidia|plugins|download-plugin}
      [--notebook 记录本] [--artifacts 产物目录] [--plugin-id 插件 id] [--expect 文件名=sha256]
CI 产物需先下载到 release/（含 .sha256 边车）；插件产物默认也在 release/。
纯插件记录（没有安装包）只能用 plugins / download-plugin：它们不调用 check_for_update。
"""
import base64
import hashlib
import os
import sys
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from bandscope.app_metadata import APP_VERSION, MATELAB_RELEASE_NOTEBOOK

CI_DIR = ROOT / "release"
OUT_DIR = ROOT / ".local" / "outputs" / f"matelab-verify-{APP_VERSION}"

_parts = APP_VERSION.split(".")
PREVIOUS_VERSION = os.environ.get("BANDSCOPE_PREVIOUS_VERSION", "").strip() or ".".join(
    [_parts[0], _parts[1], str(int(_parts[2]) - 1)]
)

#: 记录里官方插件目录的文件名（与 bandscope.builtin.updates.catalog.CATALOG_FILENAME 一致）。
CATALOG_FILENAME = "plugins-index.json"


def _expected_installers():
    """安装包期望值按需计算：纯插件校验不需要 release/ 里有安装包。"""
    expected = {}
    for flavor in ("CPU", "NVIDIA"):
        name = f"BandScope-{APP_VERSION}-Windows-x64-{flavor}-Setup.exe"
        digest = (CI_DIR / f"{name}.sha256").read_text().split()[0].strip().lower()
        expected[flavor] = {"name": name, "size": (CI_DIR / name).stat().st_size, "sha256": digest}
    return expected


def _parse_args(argv):
    if not argv:
        raise SystemExit(__doc__)
    step = argv[0]
    options = {
        "notebook": MATELAB_RELEASE_NOTEBOOK,
        "artifacts": str(CI_DIR),
        "plugin_id": "",
        "expect": {},
    }
    index = 1
    while index < len(argv):
        arg = argv[index]
        if index + 1 >= len(argv):
            raise SystemExit(f"参数缺少取值：{arg}")
        value = argv[index + 1]
        if arg == "--notebook":
            options["notebook"] = value
        elif arg == "--artifacts":
            options["artifacts"] = value
        elif arg == "--plugin-id":
            options["plugin_id"] = value
        elif arg == "--expect":
            name, separator, digest = value.partition("=")
            if not separator:
                raise SystemExit(f"--expect 需要 文件名=sha256 形式：{value!r}")
            options["expect"][name] = digest.strip().lower()
        else:
            raise SystemExit(f"未知参数：{arg}")
        index += 2
    return step, options


def credentials():
    from PyQt5.QtCore import QSettings

    from bandscope.builtin.updates.matelab_source import MatelabCredentials

    settings = QSettings("ARPES", "ARPES_3dMAP")
    username = str(settings.value("updates/matelab_username", "") or "")
    encoded = str(settings.value("updates/matelab_password_b64", "") or "")
    password = base64.b64decode(encoded).decode("utf-8") if encoded else ""
    return MatelabCredentials(username=username, password=password)


def client(notebook=MATELAB_RELEASE_NOTEBOOK):
    from bandscope.builtin.updates.matelab_source import MATELAB_API_BASE, MatelabReleaseClient

    return MatelabReleaseClient(credentials, notebook, MATELAB_API_BASE, timeout=60, opener=None)


def step_check(notebook=MATELAB_RELEASE_NOTEBOOK):
    cli = client(notebook)
    expected = _expected_installers()
    failures = []
    for flavor in ("CPU", "NVIDIA"):
        result = cli.check_for_update(PREVIOUS_VERSION, flavor)
        asset = result.installer
        want = expected[flavor]
        ok = (
            asset is not None
            and str(result.release.version) == APP_VERSION
            and asset.name == want["name"]
            and int(asset.size) == want["size"]
            and str(asset.sha256).strip().lower() == want["sha256"]
        )
        print(f"[{'PASS' if ok else 'FAIL'}] {flavor}: version={result.release.version} "
              f"name={asset.name if asset else None} size={asset.size if asset else None}", flush=True)
        if not ok:
            failures.append(flavor)
    if failures:
        raise SystemExit(f"检查更新验证失败：{failures}")


def step_download_cpu(notebook=MATELAB_RELEASE_NOTEBOOK):
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    cli = client(notebook)
    expected = _expected_installers()
    result = cli.check_for_update(PREVIOUS_VERSION, "CPU")

    def progress(sent, total):
        print(f"\r  CPU 下载: {sent / (1024 ** 2):.0f}/{total / (1024 ** 2):.0f} MiB", end="")

    path, digest = cli.download_installer(result.installer, OUT_DIR, progress=progress)
    print(flush=True)
    ok = digest.lower() == expected["CPU"]["sha256"]
    print(f"[{'PASS' if ok else 'FAIL'}] CPU 完整下载校验 sha256={digest[:16]}…", flush=True)
    if not ok:
        raise SystemExit("CPU 下载校验失败")


def _fetch_range(url, start, end):
    request = urllib.request.Request(url, headers={"Range": f"bytes={start}-{end}"})
    with urllib.request.urlopen(request, timeout=120) as response:
        return response.read()


def step_sample_nvidia(notebook=MATELAB_RELEASE_NOTEBOOK):
    cli = client(notebook)
    expected = _expected_installers()
    result = cli.check_for_update(PREVIOUS_VERSION, "NVIDIA")
    asset = result.installer
    url = asset.download_url if hasattr(asset, "download_url") else None
    if not url:
        url = getattr(asset, "url", None)
    if not url:
        raise SystemExit(f"无法取得 NVIDIA 资产下载地址：{asset!r}")
    local = CI_DIR / expected["NVIDIA"]["name"]
    size = expected["NVIDIA"]["size"]
    width = 4 * 1024 * 1024
    spans = [(0, width), ((size - width) // 2, width), (size - width, width)]
    with local.open("rb") as stream:
        for i, (offset, length) in enumerate(spans, 1):
            remote = _fetch_range(url, offset, offset + length - 1)
            stream.seek(offset)
            want = stream.read(length)
            ok = remote == want
            print(f"[{'PASS' if ok else 'FAIL'}] NVIDIA 区间抽检 {i}/3 offset={offset}", flush=True)
            if not ok:
                raise SystemExit(f"区间 {i} 不一致")


def step_plugins(notebook=MATELAB_RELEASE_NOTEBOOK, artifacts=CI_DIR, expect=None):
    """只读核对记录里的官方插件目录与插件包；不下载任何文件。"""
    cli = client(notebook)
    release = cli.fetch_catalog_release()
    assets = {asset.name: asset for asset in release.assets}
    if CATALOG_FILENAME not in assets or f"{CATALOG_FILENAME}.sig" not in assets:
        raise SystemExit("记录里没有完整的官方插件目录（plugins-index.json 与 .sig）。")
    artifacts = Path(artifacts)
    expect = dict(expect or {})
    failures = []
    for name, asset in sorted(assets.items()):
        want_digest = expect.get(name, "")
        local = artifacts / name
        if not want_digest and local.is_file():
            want_digest = hashlib.sha256(local.read_bytes()).hexdigest()
        if not want_digest:
            print(f"[SKIP] {name}：本地没有该文件且未给 --expect，跳过比对", flush=True)
            continue
        ok = str(asset.sha256).strip().lower() == want_digest
        if ok and local.is_file():
            ok = int(asset.size) == local.stat().st_size
        print(f"[{'PASS' if ok else 'FAIL'}] {name}: size={asset.size} sha256={str(asset.sha256)[:16]}…", flush=True)
        if not ok:
            failures.append(name)
    if failures:
        raise SystemExit(f"插件文件核对失败：{failures}")


def step_download_plugin(plugin_id, notebook=MATELAB_RELEASE_NOTEBOOK):
    """经 CatalogClient 完整下载一个插件包并验签；不写目录缓存。"""
    from bandscope.builtin.updates.catalog import CatalogClient

    if not plugin_id:
        raise SystemExit("download-plugin 需要 --plugin-id。")
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    catalog_client = CatalogClient(client(notebook))
    fetched = catalog_client.fetch_catalog()
    versions = fetched.catalog.stable_versions(plugin_id)
    if not versions:
        raise SystemExit(f"目录里没有 {plugin_id} 的稳定版本。")
    entry = versions[-1]
    package = catalog_client.download_package(entry, OUT_DIR)
    ok = package.verified and package.sha256 == entry.package.sha256
    print(
        f"[{'PASS' if ok else 'FAIL'}] {plugin_id} {entry.version}: "
        f"sha256={package.sha256[:16]}… verified={package.verified}",
        flush=True,
    )
    if not ok:
        raise SystemExit("插件包下载校验失败")


if __name__ == "__main__":
    step, opts = _parse_args(sys.argv[1:])
    if step == "check":
        step_check(opts["notebook"])
    elif step == "download-cpu":
        step_download_cpu(opts["notebook"])
    elif step == "sample-nvidia":
        step_sample_nvidia(opts["notebook"])
    elif step == "plugins":
        step_plugins(opts["notebook"], opts["artifacts"], opts["expect"])
    elif step == "download-plugin":
        step_download_plugin(opts["plugin_id"], opts["notebook"])
    else:
        raise SystemExit(f"未知步骤 {step!r}")
