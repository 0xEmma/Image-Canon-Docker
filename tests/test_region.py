from __future__ import annotations

import time
from pathlib import Path

import pytest

from image_canon.api import ImageCanonClient
from image_canon.auth import Auth, AuthError
from mock_server import MockServer, _jwt


def _auth(path: Path) -> Auth:
    return Auth(
        path=path,
        user={
            "token_timeStamp": int(time.time()) + 3600,
            "idToken": _jwt(3600),
            "Credentials": {
                "AccessKeyId": "dummy-access",
                "SecretAccessKey": "dummy-secret",
                "SessionToken": "dummy-session",
            },
        },
        cookies={},
        bucket={"region_code": "eu-west-1"},
    )


def test_get_file_list_uses_bucket_region_from_get_bucket_info(tmp_path: Path):
    """The bucket-info call is unsigned for the region header; object calls use
    the bucket's region code while SigV4 still uses the API Gateway region."""
    server = MockServer().start()
    try:
        auth = _auth(tmp_path / "auth.json")
        api = ImageCanonClient(auth, api_base=server.base_url)

        items, _ = api.get_file_list(limit=2)
        assert len(items) == 2

        bucket_request = next(
            request for request in server.requests if request["path"] == "/getBucketInfo"
        )
        list_request = next(
            request for request in server.requests if request["path"] == "/getFileList"
        )
        assert bucket_request["headers"]["x-ihub-user-region"] == ""
        assert list_request["headers"]["x-ihub-user-region"] == "2"
        assert api.region_code == "2"
        assert auth.bucket["region"] == "us-east-1"
        assert auth.bucket["region_code"] == "2"
    finally:
        server.stop()


class _FakeResponse:
    def __init__(self, status_code: int, text: str = "") -> None:
        self.status_code = status_code
        self.text = text
        self.headers = {}


class _FakeSession:
    def __init__(self) -> None:
        self.cookies: dict[str, str] = {}

    def request(self, **kwargs):
        return _FakeResponse(423)


def test_423_is_treated_as_stale_token(tmp_path: Path):
    auth = _auth(tmp_path / "auth.json")
    api = ImageCanonClient(
        auth,
        api_base="https://api.example.test",
        session=_FakeSession(),
    )

    with pytest.raises(AuthError):
        api._signed_request("GET", "getBucketInfo")