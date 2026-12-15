# -*- coding: utf-8 -*-
"""插件包与官方目录的 Ed25519 签名验证（随 `builtin.updates` 自包含交付）。

从旧 `bandscope.extensions.trust` 的验证逻辑迁入并保持字节级协议一致：

- 信任只来自**应用内置公钥**：不看 `author` 文本、不看文件名，也不把普通 SHA-256
  sidecar 当成来源证明；
- 签名输入是「用途前缀 + 原始文件字节」，前缀形如 `bandscope/{purpose}/v{protocol}\0`；
- 包与目录使用不同用途前缀（`plugin` / `plugins-index`），防止签名被挪作他用；
- 未知 key_id、格式错误、协议版本不符或验签失败一律抛 `TrustError`，绝不降级。
"""
from __future__ import annotations

import base64
import binascii
import json
from dataclasses import dataclass
from pathlib import Path
from typing import Dict, Mapping, Optional

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

#: 签名协议版本。宿主只接受自己支持的协议，其它一律拒绝而不是“尽量解释”。
SIGNATURE_PROTOCOL = 1

#: 支持的签名算法标识。
ALGORITHM_ED25519 = "ed25519"

#: 签名用途前缀。包与目录必须不同，避免一种签名被搬到另一种用途上复用。
PURPOSE_PLUGIN = "plugin"
PURPOSE_CATALOG = "plugins-index"

#: 签名 sidecar 的后缀：`X.bsplugin` -> `X.bsplugin.sig`。
SIGNATURE_SUFFIX = ".sig"

#: sidecar 最大长度。它只装一个 Base64 签名，超过就是异常输入。
MAX_SIGNATURE_BYTES = 8 * 1024

#: 内置可信公钥：`key_id` -> Base64 原始 32 字节 Ed25519 公钥。
#:
#: 与 1.x 宿主内置的官方发布公钥保持一致；目录不能自行添加可信公钥，未知 key_id
#: 一律按未验证处理。
TRUSTED_PLUGIN_KEYS: Dict[str, str] = {
    "bandscope-official-2026": "rkNcjzaNQPwzKDwvM2ykL+tbb5/tqDPtq0Y2jKOHtUA=",
}

#: 来源标签（与旧实现保持同值，供目录/插件界面展示）。
SOURCE_OFFICIAL = "official"
SOURCE_LOCAL = "local"
SOURCE_LEGACY = "legacy"
SOURCE_INVALID = "invalid"


class TrustError(Exception):
    """签名缺失、格式错误、密钥未知或验签失败。"""


@dataclass(frozen=True)
class SignatureEnvelope:
    """一份签名 sidecar 的解析结果。"""

    protocol: int
    key_id: str
    algorithm: str
    signature: bytes

    def to_payload(self) -> dict:
        return {
            "protocol": int(self.protocol),
            "key_id": str(self.key_id),
            "algorithm": str(self.algorithm),
            "signature": base64.b64encode(self.signature).decode("ascii"),
        }


def signature_payload(purpose: str, data: bytes, *, protocol: int = SIGNATURE_PROTOCOL) -> bytes:
    """签名与验签共用的字节序列：用途前缀 + 协议版本 + 原始字节。"""
    prefix = f"bandscope/{purpose}/v{int(protocol)}\x00".encode("ascii")
    return prefix + bytes(data)


def parse_signature(payload) -> SignatureEnvelope:
    """解析 sidecar 内容；任何结构问题都转成可展示的 `TrustError`。"""
    if isinstance(payload, (bytes, bytearray)):
        try:
            text = bytes(payload).decode("utf-8")
        except UnicodeDecodeError as exc:
            raise TrustError("签名文件不是有效的 UTF-8 文本。") from exc
    else:
        text = str(payload)
    try:
        raw = json.loads(text)
    except ValueError as exc:
        raise TrustError("签名文件不是有效的 JSON。") from exc
    if not isinstance(raw, Mapping):
        raise TrustError("签名文件顶层必须是对象。")

    try:
        protocol = int(raw.get("protocol"))
    except (TypeError, ValueError) as exc:
        raise TrustError("签名文件缺少有效的 protocol。") from exc
    if protocol != SIGNATURE_PROTOCOL:
        raise TrustError(
            f"签名协议版本 {protocol} 不受支持（当前支持 {SIGNATURE_PROTOCOL}）。"
        )

    algorithm = str(raw.get("algorithm") or "").strip().lower()
    if algorithm != ALGORITHM_ED25519:
        raise TrustError(f"不支持的签名算法：{raw.get('algorithm')!r}。")

    key_id = str(raw.get("key_id") or "").strip()
    if not key_id:
        raise TrustError("签名文件缺少 key_id。")

    encoded = str(raw.get("signature") or "").strip()
    if not encoded:
        raise TrustError("签名文件缺少 signature。")
    try:
        signature = base64.b64decode(encoded, validate=True)
    except (binascii.Error, ValueError) as exc:
        raise TrustError("签名内容不是有效的 Base64。") from exc

    return SignatureEnvelope(protocol, key_id, algorithm, signature)


def load_signature(path) -> SignatureEnvelope:
    target = Path(path)
    try:
        payload = target.read_bytes()
    except OSError as exc:
        raise TrustError(f"无法读取签名文件：{exc}") from exc
    if len(payload) > MAX_SIGNATURE_BYTES:
        raise TrustError("签名文件超出合理大小，已拒绝。")
    return parse_signature(payload)


def sidecar_path(package_path) -> Path:
    """包旁的签名文件路径：`BandScope-x-1.0.0.bsplugin.sig`。"""
    return Path(str(package_path) + SIGNATURE_SUFFIX)


def verify_signature(
    data: bytes,
    envelope: SignatureEnvelope,
    *,
    purpose: str,
    trusted_keys: Optional[Mapping[str, str]] = None,
    protocol: int = SIGNATURE_PROTOCOL,
) -> str:
    """用内置公钥验证 `data`；成功返回 `key_id`，失败抛 `TrustError`。"""
    keys = TRUSTED_PLUGIN_KEYS if trusted_keys is None else trusted_keys
    if int(envelope.protocol) != int(protocol):
        raise TrustError("签名协议版本与当前宿主不一致。")
    encoded = keys.get(envelope.key_id)
    if not encoded:
        raise TrustError(
            f"签名使用未知密钥 {envelope.key_id}；宿主内置密钥中没有它，无法确认来源。"
        )
    try:
        raw_key = base64.b64decode(str(encoded).strip(), validate=True)
    except (binascii.Error, ValueError) as exc:
        raise TrustError(f"内置公钥 {envelope.key_id} 不是有效的 Base64。") from exc
    try:
        public_key = Ed25519PublicKey.from_public_bytes(raw_key)
    except ValueError as exc:
        raise TrustError(f"内置公钥 {envelope.key_id} 不是有效的 Ed25519 公钥。") from exc
    try:
        public_key.verify(
            envelope.signature,
            signature_payload(purpose, data, protocol=envelope.protocol),
        )
    except InvalidSignature as exc:
        raise TrustError("签名校验失败：内容与签名不匹配，文件可能已损坏或被篡改。") from exc
    return envelope.key_id


def build_signature(
    private_key,
    data: bytes,
    *,
    purpose: str,
    key_id: str,
    protocol: int = SIGNATURE_PROTOCOL,
) -> SignatureEnvelope:
    """用私钥为 `data` 生成签名 sidecar 内容（测试与发布脚本用）。"""
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

    if not isinstance(private_key, Ed25519PrivateKey):
        raise TrustError("签名私钥必须是 Ed25519 私钥。")
    identifier = str(key_id or "").strip()
    if not identifier:
        raise TrustError("签名必须带 key_id。")
    signature = private_key.sign(signature_payload(purpose, data, protocol=protocol))
    return SignatureEnvelope(protocol, identifier, ALGORITHM_ED25519, signature)


def write_signature_sidecar(target, envelope: SignatureEnvelope) -> Path:
    """把签名写到 `<target>.sig`；返回写出的路径。"""
    path = sidecar_path(target)
    payload = json.dumps(envelope.to_payload(), ensure_ascii=False, indent=2)
    path.write_text(payload + "\n", encoding="utf-8")
    return path


def verify_file(
    path,
    *,
    purpose: str,
    trusted_keys: Optional[Mapping[str, str]] = None,
) -> str:
    """验证 `path` 与其 `.sig` sidecar；返回签名使用的 key_id。"""
    target = Path(path)
    try:
        data = target.read_bytes()
    except OSError as exc:
        raise TrustError(f"无法读取待验证文件：{exc}") from exc
    envelope = load_signature(sidecar_path(target))
    return verify_signature(data, envelope, purpose=purpose, trusted_keys=trusted_keys)
