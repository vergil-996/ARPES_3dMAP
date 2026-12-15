# -*- coding: utf-8 -*-
"""builtin.updates 测试夹具（合成目录、测试密钥与假客户端），不读取真实网络或用户目录。"""
from __future__ import annotations

import base64
import hashlib
import io
import json
from pathlib import Path
from typing import Any, Dict, Iterable, Mapping, Optional, Sequence, Tuple

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from bandscope.builtin.updates import trust
from bandscope.builtin.updates.update_service import (
    ReleaseAsset,
    ReleaseInfo,
    SemanticVersion,
)

TEST_KEY_ID = "bandscope-test-key"
GITHUB_ASSET_BASE = "https://github.com/example/bandscope/releases/download/v2.0.0/"


def make_keys():
    private_key = Ed25519PrivateKey.generate()
    raw = private_key.public_key().public_bytes(
        encoding=serialization.Encoding.Raw, format=serialization.PublicFormat.Raw
    )
    encoded = base64.b64encode(raw).decode("ascii")
    return private_key, {TEST_KEY_ID: encoded}


def sha256_hex(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def make_asset(
    name: str,
    data: bytes,
    *,
    url: Optional[str] = None,
    signed_content: Optional[bytes] = None,
) -> Dict[str, Any]:
    return {
        "name": name,
        "url": url or (GITHUB_ASSET_BASE + name),
        "size": len(data),
        "sha256": sha256_hex(data),
    }


def make_entry(
    plugin_id: str = "demo.plugin",
    version: str = "1.0.0",
    *,
    requires_app: str = ">=2.0.0,<3.0.0",
    api_version: Any = "2.0",
    name: Optional[str] = None,
    package_bytes: bytes = b"FAKE-BSPLUGIN-PACKAGE",
    signed: bool = False,
    private_key: Optional[Ed25519PrivateKey] = None,
    notes: str = "",
) -> Dict[str, Any]:
    package_name = f"{plugin_id}-{version}.bsplugin"
    entry: Dict[str, Any] = {
        "id": plugin_id,
        "name": name or plugin_id,
        "version": version,
        "requires_app": requires_app,
        "api_version": api_version,
        "package": make_asset(package_name, package_bytes),
        "notes": notes,
    }
    if signed and private_key is not None:
        envelope = trust.build_signature(
            private_key,
            package_bytes,
            purpose=trust.PURPOSE_PLUGIN,
            key_id=TEST_KEY_ID,
        )
        signature_bytes = (
            json.dumps(envelope.to_payload(), ensure_ascii=False, indent=2) + "\n"
        ).encode("utf-8")
        entry["signature"] = make_asset(package_name + ".sig", signature_bytes)
    return entry


def make_catalog_payload(
    entries: Sequence[Mapping[str, Any]],
    *,
    revision: int = 1,
    host_version: str = "2.0.0",
    host_apis: Sequence[str] = ("2.0",),
    schema: int = 1,
    generated_at: str = "2026-12-16T00:00:00+00:00",
) -> bytes:
    payload = {
        "schema": schema,
        "revision": revision,
        "generated_at": generated_at,
        "host": {"app_version": host_version, "api_versions": list(host_apis)},
        "plugins": list(entries),
    }
    return json.dumps(payload, ensure_ascii=False, indent=2).encode("utf-8")


def signed_catalog_bytes(
    private_key: Ed25519PrivateKey, payload: bytes, *, key_id: str = TEST_KEY_ID
) -> bytes:
    envelope = trust.build_signature(
        private_key, payload, purpose=trust.PURPOSE_CATALOG, key_id=key_id
    )
    return (json.dumps(envelope.to_payload(), ensure_ascii=False, indent=2) + "\n").encode(
        "utf-8"
    )


def write_signed_catalog(
    path: Path,
    payload: bytes,
    private_key: Ed25519PrivateKey,
    *,
    key_id: str = TEST_KEY_ID,
) -> Path:
    path.write_bytes(payload)
    signature = signed_catalog_bytes(private_key, payload, key_id=key_id)
    trust.sidecar_path(path).write_bytes(signature)
    return path


class FakeResponse(io.BytesIO):
    def __init__(self, data: bytes, url: str = "") -> None:
        super().__init__(data)
        self._url = url

    def geturl(self) -> str:
        return self._url

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        self.close()
        return False


class FakeOpener:
    """按 URL 返回预置字节的 urlopen 替身。"""

    def __init__(self, mapping: Mapping[str, Any]):
        self.mapping = dict(mapping)
        self.calls = []

    def __call__(self, request_or_url, *_args, **_kwargs):
        url = request_or_url if isinstance(request_or_url, str) else request_or_url.full_url
        self.calls.append(url)
        payload = self.mapping.get(url)
        if payload is None:
            raise AssertionError(f"未预期的下载地址：{url}")
        if isinstance(payload, Exception):
            raise payload
        return FakeResponse(payload, url=url)


class FakeReleaseClient:
    source_label = "GitHub"

    def __init__(self, release: ReleaseInfo, *error: Exception):
        self.release = release
        self._error = error[0] if error else None
        self.calls = 0

    def fetch_latest_release(self) -> ReleaseInfo:
        self.calls += 1
        if self._error is not None:
            raise self._error
        return self.release


class FakeCatalogClient:
    def __init__(self, fetched=None, error: Optional[Exception] = None):
        self.fetched = fetched
        self.error = error
        self.fetch_calls = 0
        self.source_label = "GitHub"

    def fetch_catalog(self, destination_dir=None):
        self.fetch_calls += 1
        if self.error is not None:
            raise self.error
        return self.fetched


def make_release_for_catalog(
    catalog_payload: bytes,
    catalog_signature: bytes,
    *,
    version: str = "2.0.0",
    extra_assets: Sequence[Tuple[str, bytes]] = (),
) -> ReleaseInfo:
    index_url = GITHUB_ASSET_BASE + "plugins-index.json"
    sig_url = GITHUB_ASSET_BASE + "plugins-index.json.sig"
    assets = [
        ReleaseAsset(
            name="plugins-index.json",
            download_url=index_url,
            size=len(catalog_payload),
            sha256=sha256_hex(catalog_payload),
        ),
        ReleaseAsset(
            name="plugins-index.json.sig",
            download_url=sig_url,
            size=len(catalog_signature),
            sha256=sha256_hex(catalog_signature),
        ),
    ]
    for name, data in extra_assets:
        assets.append(
            ReleaseAsset(
                name=name,
                download_url=GITHUB_ASSET_BASE + name,
                size=len(data),
                sha256=sha256_hex(data),
            )
        )
    return ReleaseInfo(
        version=SemanticVersion.parse(version),
        tag_name=f"v{version}",
        title=f"BandScope {version}",
        notes="",
        page_url="https://github.com/example/bandscope/releases",
        published_at="",
        assets=tuple(assets),
    )
