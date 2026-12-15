# -*- coding: utf-8 -*-
"""Ed25519 签名验证与来源分级。

信任只来自内置公钥；包与官方目录使用不同用途前缀，防止签名被挪作他用。
签名输入是「用途前缀 + 原始文件字节」，验签方与签名方共用 ``signature_payload``。
"""
from __future__ import annotations

import base64
import binascii
import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, Mapping, Optional

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey, Ed25519PublicKey

from bandscope.contracts.errors import BandScopeError, ErrorCode

#: 签名协议版本。
SIGNATURE_PROTOCOL = 1

#: 支持的签名算法标识。
ALGORITHM_ED25519 = "ed25519"

#: 签名用途前缀。
PURPOSE_PLUGIN = "plugin"
PURPOSE_CATALOG = "plugins-index"

#: 签名 sidecar 后缀：X.bsplugin -> X.bsplugin.sig。
SIGNATURE_SUFFIX = ".sig"

#: sidecar 最大长度（只装一个 Base64 签名）。
MAX_SIGNATURE_BYTES = 8 * 1024

#: 内置可信公钥：key_id -> Base64 原始 32 字节 Ed25519 公钥。
TRUSTED_PLUGIN_KEYS: Dict[str, str] = {
    "bandscope-official-2026": "rkNcjzaNQPwzKDwvM2ykL+tbb5/tqDPtq0Y2jKOHtUA=",
}

#: 来源标签。
SOURCE_OFFICIAL = "official"
SOURCE_LOCAL = "local"
SOURCE_LEGACY = "legacy"
SOURCE_INVALID = "invalid"


class TrustError(BandScopeError):
    """签名缺失、格式错误、密钥未知或验签失败。"""

    def __init__(self, message: str = "", *, details: Optional[Mapping[str, Any]] = None) -> None:
        super().__init__(ErrorCode.SIGNATURE_INVALID, message, details=details)


@dataclass(frozen=True)
class SignatureEnvelope:
    protocol: int
    key_id: str
    algorithm: str
    signature: bytes

    def to_payload(self) -> Dict[str, Any]:
        return {
            "protocol": int(self.protocol),
            "key_id": str(self.key_id),
            "algorithm": str(self.algorithm),
            "signature": base64.b64encode(self.signature).decode("ascii"),
        }


def encode_public_key(public_key: Ed25519PublicKey) -> str:
    from cryptography.hazmat.primitives import serialization

    raw = public_key.public_bytes(
        encoding=serialization.Encoding.Raw,
        format=serialization.PublicFormat.Raw,
    )
    return base64.b64encode(raw).decode("ascii")


def signature_payload(purpose: str, data: bytes, *, protocol: int = SIGNATURE_PROTOCOL) -> bytes:
    prefix = f"bandscope/{purpose}/v{int(protocol)}\x00".encode("ascii")
    return prefix + bytes(data)


def parse_signature(payload: Any) -> SignatureEnvelope:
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
        raise TrustError(f"签名协议版本 {protocol} 不受支持（当前支持 {SIGNATURE_PROTOCOL}）。")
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


def load_signature(path: Any) -> SignatureEnvelope:
    target = Path(path)
    try:
        payload = target.read_bytes()
    except OSError as exc:
        raise TrustError(f"无法读取签名文件：{exc}") from exc
    if len(payload) > MAX_SIGNATURE_BYTES:
        raise TrustError("签名文件超出合理大小，已拒绝。")
    return parse_signature(payload)


def sidecar_path(package_path: Any) -> Path:
    return Path(str(package_path) + SIGNATURE_SUFFIX)


def verify_signature(
    data: bytes,
    envelope: SignatureEnvelope,
    *,
    purpose: str,
    trusted_keys: Optional[Mapping[str, str]] = None,
    protocol: int = SIGNATURE_PROTOCOL,
) -> str:
    """用内置公钥验证 ``data``；成功返回 key_id，失败抛 ``TrustError``。"""
    keys = TRUSTED_PLUGIN_KEYS if trusted_keys is None else trusted_keys
    if int(envelope.protocol) != int(protocol):
        raise TrustError("签名协议版本与当前宿主不一致。")
    encoded = keys.get(envelope.key_id)
    if not encoded:
        raise TrustError(f"签名使用未知密钥 {envelope.key_id}；宿主内置密钥中没有它，无法确认来源。")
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
    private_key: Any,
    data: bytes,
    *,
    purpose: str,
    key_id: str,
    protocol: int = SIGNATURE_PROTOCOL,
) -> SignatureEnvelope:
    if not isinstance(private_key, Ed25519PrivateKey):
        raise TrustError("签名私钥必须是 Ed25519 私钥。")
    identifier = str(key_id or "").strip()
    if not identifier:
        raise TrustError("签名必须带 key_id。")
    signature = private_key.sign(signature_payload(purpose, data, protocol=protocol))
    return SignatureEnvelope(protocol, identifier, ALGORITHM_ED25519, signature)


def write_signature_sidecar(target: Any, envelope: SignatureEnvelope) -> Path:
    path = sidecar_path(target)
    payload = json.dumps(envelope.to_payload(), ensure_ascii=False, indent=2)
    path.write_text(payload + "\n", encoding="utf-8")
    return path


def verify_file(path: Any, *, purpose: str, trusted_keys: Optional[Mapping[str, str]] = None) -> str:
    target = Path(path)
    try:
        data = target.read_bytes()
    except OSError as exc:
        raise TrustError(f"无法读取待验证文件：{exc}") from exc
    envelope = load_signature(sidecar_path(target))
    return verify_signature(data, envelope, purpose=purpose, trusted_keys=trusted_keys)


@dataclass(frozen=True)
class PackageSource:
    """本地包旁的签名检查结果（不导入任何插件代码）。"""

    kind: str
    key_id: str = ""
    reason: str = ""
    package_sha256: str = ""

    @property
    def verified(self) -> bool:
        return self.kind == SOURCE_OFFICIAL

    @property
    def rejected(self) -> bool:
        return self.kind == SOURCE_INVALID


def inspect_package_source(
    path: Any,
    *,
    purpose: str = PURPOSE_PLUGIN,
    trusted_keys: Optional[Mapping[str, str]] = None,
) -> PackageSource:
    """检查包旁是否有可验证的官方签名；有签名但验不过必须拒绝。"""
    target = Path(path)
    signature_file = sidecar_path(target)
    if not signature_file.is_file():
        return PackageSource(kind=SOURCE_LOCAL)
    try:
        key_id = verify_file(target, purpose=purpose, trusted_keys=trusted_keys)
    except TrustError as exc:
        return PackageSource(kind=SOURCE_INVALID, reason=str(exc))
    return PackageSource(kind=SOURCE_OFFICIAL, key_id=key_id)


def describe_source(source: Optional[Mapping[str, Any]]) -> str:
    data = dict(source or {})
    kind = str(data.get("kind") or SOURCE_LOCAL)
    if kind == SOURCE_OFFICIAL and data.get("verified"):
        key_id = str(data.get("key_id") or "")
        return f"官方已验证（{key_id}）" if key_id else "官方已验证"
    if kind == SOURCE_LEGACY:
        return "历史未验证（迁移自旧版本安装）"
    if data.get("accepted_unverified") or data.get("verified"):
        return "本地未验证（已确认）"
    return "本地未验证"
