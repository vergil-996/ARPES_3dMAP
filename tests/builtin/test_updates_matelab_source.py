# -*- coding: utf-8 -*-
"""MatElab 更新源：检查更新后的安装包引用在下载时仍可用。"""
from __future__ import annotations

import hashlib
import io
import tempfile
import unittest
from pathlib import Path

from bandscope.builtin.updates.matelab_source import (
    MatelabCredentials,
    MatelabReleaseClient,
    _FileRef,
)
from bandscope.builtin.updates.update_service import ReleaseAsset, UpdateError

INSTALLER_NAME = "BandScope-2.0.3-Windows-x64-CPU-Setup.exe"


class _FakeResponse(io.BytesIO):
    def __init__(self, data: bytes, url: str) -> None:
        super().__init__(data)
        self._url = url

    def geturl(self) -> str:
        return self._url


class MatelabInstallerDownloadTests(unittest.TestCase):
    def _client(self, opener):
        client = MatelabReleaseClient(
            lambda: MatelabCredentials("alice", "pw"),
            opener=opener,
        )
        # 不要求真实登录：下载 URL 只需一个当前令牌。
        client._token = lambda: "test-token"  # type: ignore[method-assign]
        return client

    def test_download_refreshes_asset_refs_when_client_has_not_checked(self):
        payload = b"FAKE-INSTALLER-BYTES"
        digest = hashlib.sha256(payload).hexdigest()
        requests = []

        def opener(request, timeout=None):
            requests.append(request.full_url)
            return _FakeResponse(payload, request.full_url)

        client = self._client(opener)
        refreshes = []

        def refresh():
            refreshes.append(True)
            with client._lock:
                client._asset_files[INSTALLER_NAME] = _FileRef(
                    eln_id=7,
                    item_id=9,
                    server="localhost",
                    filename=INSTALLER_NAME,
                    sha256=digest,
                    size=len(payload),
                )
            return None

        client.fetch_latest_release = refresh
        asset = ReleaseAsset(
            name=INSTALLER_NAME,
            download_url="https://github.com/example/releases/download/v2.0.3/x.exe",
            size=len(payload),
            sha256=digest,
        )
        with tempfile.TemporaryDirectory() as tmp:
            partial = Path(tmp) / (INSTALLER_NAME + ".part")
            partial.write_bytes(b"existing")
            path, actual = client.download_installer(asset, destination_dir=Path(tmp))
            self.assertEqual(Path(path).read_bytes(), payload)
            self.assertEqual(partial.read_bytes(), b"existing")
        self.assertEqual(actual, digest)
        self.assertEqual(refreshes, [True])
        self.assertEqual(len(requests), 1)
        self.assertIn(f"f={INSTALLER_NAME}", requests[0])
        self.assertIn("token=test-token", requests[0])

    def test_download_reports_expired_when_refresh_still_has_no_file(self):
        payload = b"FAKE-INSTALLER-BYTES"
        digest = hashlib.sha256(payload).hexdigest()

        def opener(request, timeout=None):
            raise AssertionError("缺少安装包引用时不应请求下载地址")

        client = self._client(opener)
        client.fetch_latest_release = lambda: None
        asset = ReleaseAsset(
            name=INSTALLER_NAME,
            download_url="https://github.com/example/releases/download/v2.0.3/x.exe",
            size=len(payload),
            sha256=digest,
        )
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaises(UpdateError) as caught:
                client.download_installer(asset, destination_dir=Path(tmp))
        self.assertIn("安装包信息已过期", str(caught.exception))


if __name__ == "__main__":
    unittest.main()
