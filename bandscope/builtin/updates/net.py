# -*- coding: utf-8 -*-
"""更新服务与插件目录共用的 HTTPS 取件原语。

两条下载路径接受的文件完全不同——更新服务只收 ``.exe`` 安装器，插件目录要收
JSON 目录和 ``.bsplugin`` 包——所以这里**只**抽真正共用的部分：HTTPS + 主机
白名单、超时、分块读取、进度回调、取消判定、大小与 SHA-256 校验、以及“先写
独立临时件再无覆盖交付”的落盘方式。接受什么文件、多大上限，由调用方决定。

本模块不导入 Qt，也不导入 ``update_service``；错误类型自成一层，调用方按需
包装成自己的用户可读异常。
"""
from __future__ import annotations

import hashlib
import os
import re
import stat
import urllib.error
import urllib.request
import uuid
from pathlib import Path
from typing import Callable, Optional, Tuple
from urllib.parse import urlparse

DEFAULT_TIMEOUT_SECONDS = 20
DOWNLOAD_CHUNK_SIZE = 1024 * 1024

#: 允许的下载主机。请求 URL 与重定向后的最终 URL 都要过这一关。
ALLOWED_DOWNLOAD_HOSTS = {
    "github.com",
    "www.github.com",
    "objects.githubusercontent.com",
    "release-assets.githubusercontent.com",
}


def _normalize_hosts(allowed_hosts) -> set:
    if allowed_hosts is None:
        return ALLOWED_DOWNLOAD_HOSTS
    return {str(host).strip().lower() for host in allowed_hosts if str(host).strip()}

_SHA256_PATTERN = re.compile(r"[0-9a-f]{64}")


class NetworkError(RuntimeError):
    """可展示的网络或下载失败。"""


class UntrustedHostError(NetworkError):
    """下载地址不是受信任的 HTTPS 主机。"""


class DownloadIntegrityError(NetworkError):
    """下载内容的大小或摘要与声明不符。"""


def normalize_sha256(value) -> str:
    """接受 ``sha256:<hex>`` 或裸 hex，返回小写 64 位十六进制；无效返回空串。"""
    digest = str(value or "").strip().lower()
    if digest.startswith("sha256:"):
        digest = digest.partition(":")[2]
    return digest if _SHA256_PATTERN.fullmatch(digest) else ""


def ensure_https_download_url(url: str, allowed_hosts=None) -> None:
    """下载地址必须是受信任主机的 HTTPS 地址；否则拒绝。

    ``allowed_hosts`` 为空时使用 GitHub 主机白名单；MatElab 等其他更新源
    传入自己的主机集合。比较只按主机名，端口不在此处限制。
    """
    parsed = urlparse(str(url or ""))
    if parsed.scheme.lower() != "https" or (parsed.hostname or "").lower() not in _normalize_hosts(allowed_hosts):
        raise UntrustedHostError(f"资源使用了不受信任的下载地址：{url}")


def request(url: str, *, accept: str = "", user_agent: str = "") -> urllib.request.Request:
    """构造一个带默认请求头的 GET 请求。"""
    headers = {}
    if accept:
        headers["Accept"] = accept
    if user_agent:
        headers["User-Agent"] = user_agent
    return urllib.request.Request(str(url), headers=headers)


def open_stream(
    url: str,
    *,
    opener: Optional[Callable[..., object]] = None,
    timeout: int = DEFAULT_TIMEOUT_SECONDS,
    accept: str = "",
    user_agent: str = "",
    allowed_hosts=None,
):
    """打开一个受信任主机的 HTTPS 流；网络失败转成可展示的 :class:`NetworkError`。"""
    ensure_https_download_url(url, allowed_hosts=allowed_hosts)
    open_function = opener or urllib.request.urlopen
    try:
        return open_function(request(url, accept=accept, user_agent=user_agent), timeout=timeout)
    except urllib.error.HTTPError as exc:
        if exc.code == 404:
            raise NetworkError("远端还没有发布该资源。") from exc
        raise NetworkError(f"下载服务返回 HTTP {exc.code}。") from exc
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        reason = getattr(exc, "reason", exc)
        raise NetworkError(f"无法连接下载服务：{reason}") from exc


def valid_filename(name: str) -> bool:
    """拒绝目录、Windows 备用数据流、设备名与别名。"""
    return bool(
        name and name == name.rstrip(". ") and Path(name).name == name
        and not re.search(r'[\\/:*?"<>|\x00-\x1f]', name)
        and not re.fullmatch(r"(?:con|prn|aux|nul|com[1-9]|lpt[1-9])(?:\..*)?", name, re.I)
    )


def check_directory(path: Path) -> None:
    """缓存树的任何既有路径分量都不能是链接或重解析点。"""
    folder = path.absolute()
    if ".." in folder.parts:
        raise ValueError("下载目录不能包含上级目录。")
    for node in (*reversed(folder.parents), folder):
        try:
            info = node.lstat()
        except FileNotFoundError:
            break
        if (not stat.S_ISDIR(info.st_mode)
                or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT):
            raise OSError(f"下载目录存在链接或类型不符：{node}")


def file_identity(path: Path, *, single_link: bool = False) -> tuple[int, int]:
    info = path.lstat()
    if (not stat.S_ISREG(info.st_mode) or not info.st_ino or (single_link and info.st_nlink != 1)
            or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT):
        raise OSError(f"无法确认下载文件身份：{path}")
    return info.st_dev, info.st_ino


def discard_created(path: Path, identity: tuple[int, int]) -> None:
    """只能撤回本次创建且未被替换的文件。"""
    try:
        if file_identity(path) == identity:
            path.unlink()
    except OSError:
        pass


def save_stream(
    stream,
    target: Path,
    *,
    max_bytes: int = 0,
    expected_size: int = 0,
    expected_sha256: str = "",
    progress: Optional[Callable[[int, int], None]] = None,
    cancelled: Optional[Callable[[], bool]] = None,
    chunk_size: int = DOWNLOAD_CHUNK_SIZE,
) -> Tuple[Path, str]:
    """把响应流写入 ``target``，校验通过后才落盘；返回 ``(路径, 实际摘要)``。

    每次独占临时文件。发布时再次以文件系统的无覆盖操作排除同名竞争。
    """
    target = Path(target)
    target.parent.mkdir(parents=True, exist_ok=True)
    if not valid_filename(target.name) or os.path.lexists(target):
        raise FileExistsError(f"下载目标已存在或无效，未覆盖：{target}")
    partial = target.parent / f".bandscope-{uuid.uuid4().hex}.part"
    expected_digest = normalize_sha256(expected_sha256)

    received = 0
    digest = hashlib.sha256()
    identity = None
    try:
        with partial.open("xb") as output:
            identity = file_identity(partial)
            while True:
                if cancelled is not None and cancelled():
                    raise NetworkError("下载已取消。")
                chunk = stream.read(chunk_size)
                if not chunk:
                    break
                received += len(chunk)
                if max_bytes and received > max_bytes:
                    raise NetworkError(f"下载内容超过安全上限（{max_bytes} 字节），已拒绝。")
                digest.update(chunk)
                output.write(chunk)
                if progress is not None:
                    progress(received, int(expected_size or 0))
        actual = digest.hexdigest()
        if expected_size and received != int(expected_size):
            raise DownloadIntegrityError(
                f"下载大小不完整：预期 {int(expected_size)} 字节，实际 {received} 字节。"
            )
        if expected_digest and actual != expected_digest:
            raise DownloadIntegrityError("SHA-256 校验失败，文件可能损坏或已被篡改。")
        if cancelled is not None and cancelled():
            raise NetworkError("下载已取消。")
        if file_identity(partial) != identity:
            raise OSError("下载临时文件已被替换。")
        if os.name == "nt":
            os.rename(partial, target)  # Windows 上不替换已存在的目标。
        else:
            os.link(partial, target)
    finally:
        if identity is not None:
            discard_created(partial, identity)
    return target, actual
