from __future__ import annotations

import json
import time
from pathlib import Path

import pytest

from image_canon.api import ImageCanonClient
from image_canon.auth import Auth, refresh_session
from image_canon.downloader import Downloader
from mock_server import MockServer, _jwt


def _auth(path: Path, exp_in_seconds: int = 3600) -> Auth:
    return Auth(
        path=path,
        user={
            "token_timeStamp": int(time.time()) + exp_in_seconds,
            "idToken": _jwt(exp_in_seconds),
            "Credentials": {
                "AccessKeyId": "dummy-access",
                "SecretAccessKey": "dummy-secret",
                "SessionToken": "dummy-session",
            },
        },
        cookies={},
        bucket={"region_code": "eu-west-1"},
    )


@pytest.fixture()
def server():
    mock = MockServer().start()
    try:
        yield mock
    finally:
        mock.stop()


def test_downloads_all_pages_and_dedupes(server, tmp_path: Path):
    auth = _auth(tmp_path / "auth.json")
    api = ImageCanonClient(auth, api_base=server.base_url)
    downloads = tmp_path / "downloads"
    downloader = Downloader(auth, api, downloads, concurrency=2)

    first = downloader.sync_once()
    assert first.listed == 4
    assert first.downloaded == 4
    assert first.failed == 0

    assert (downloads / "2026/12/img-001.jpg").read_bytes().endswith(b"original-jpeg")
    # No original for img-002, so the preview JPEG is used.
    assert (downloads / "2026/12/img-002.jpg").read_bytes().endswith(b"preview-cr3")
    assert (downloads / "2026/12/img-003.mp4").read_bytes().endswith(b"original-mp4")
    # Flat real-world item: imageId/sourceDevice/datePath, no imgInfo wrapper.
    assert (downloads / "2026/12/img-004.jpg").read_bytes().endswith(
        b"original-flat-jpeg"
    )

    manifest = json.loads((downloads / "manifest.json").read_text())
    assert len(manifest["files"]) == 4

    second = downloader.sync_once()
    assert second.listed == 4
    assert second.downloaded == 0
    assert second.skipped == 4


def test_dry_run_downloads_nothing(server, tmp_path: Path):
    auth = _auth(tmp_path / "auth.json")
    api = ImageCanonClient(auth, api_base=server.base_url)
    downloads = tmp_path / "downloads"
    downloader = Downloader(auth, api, downloads, dry_run=True)

    summary = downloader.sync_once()
    assert summary.downloaded == 4
    assert not (downloads / "2026/12/img-001.jpg").exists()


def test_refresh_session_updates_credentials(tmp_path: Path):
    old_id = _jwt(60)
    new_id = _jwt(3600)

    class FakeApi:
        def refresh_token(self, id_token, nonce):
            assert id_token == old_id
            assert nonce
            return {"idToken": new_id, "state": ""}

        def sts_credentials(self, id_token):
            assert id_token == new_id
            return {
                "AccessKeyId": "new-access",
                "SecretAccessKey": "new-secret",
                "SessionToken": "new-session",
            }

    auth = _auth(tmp_path / "auth.json")
    auth.user["idToken"] = old_id
    refresh_session(auth, FakeApi())

    assert auth.user["idToken"] == new_id
    assert auth.user["Credentials"]["AccessKeyId"] == "new-access"
    assert auth.user["token_timeStamp"] > 0