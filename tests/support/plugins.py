# -*- coding: utf-8 -*-
"""测试签名密钥与签名 sidecar 构造器（供发布链路测试复用）。

只使用临时目录里的合成数据：不依赖本机已安装插件、实验文件或用户注册表。
Wave 5 起 1.x 插件宿主（``bandscope.extensions.*``）与根目录兼容模块已退役，
本模块只保留 2.0 内核信任链仍然需要的签名辅助。
"""
from __future__ import annotations

from pathlib import Path


def test_signing_key(key_id: str = "test-key"):
    """临时生成的测试密钥；不依赖正式 Secret。返回 ``(key_id, 私钥, 可信公钥表)``。"""
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

    from bandscope.kernel.trust import encode_public_key

    private_key = Ed25519PrivateKey.generate()
    return key_id, private_key, {key_id: encode_public_key(private_key.public_key())}


def sign_archive(path, *, key_id, private_key, purpose=None) -> Path:
    """为合成包写一份真实签名 sidecar；返回 sidecar 路径。"""
    from bandscope.kernel.trust import (
        PURPOSE_PLUGIN,
        build_signature,
        write_signature_sidecar,
    )

    target = Path(path)
    envelope = build_signature(
        private_key,
        target.read_bytes(),
        purpose=purpose or PURPOSE_PLUGIN,
        key_id=key_id,
    )
    return write_signature_sidecar(target, envelope)
