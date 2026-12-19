from __future__ import annotations

import time
from pathlib import Path

from image_canon.api import ImageCanonClient
from image_canon.auth import Auth
from mock_server import _jwt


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
        bucket={
            "region": "us-east-1",
            "region_code": "2",
            "original": {"bucket": "bucket-original", "keybase": "images/original/user"},
            "expand_original": {
                "bucket": "bucket-expand",
                "keybase": "images/expand_original/user",
            },
            "extra_large": {
                "bucket": "bucket-preview",
                "keybase": "images/preview/user",
            },
        },
    )


class FakeS3:
    def __init__(self) -> None:
        self.params = None

    def generate_presigned_url(self, operation, Params, ExpiresIn):
        self.params = Params
        return f"https://bucket.example/{Params['Key']}"


def test_presign_uses_source_device_date_path_and_expand_original(tmp_path: Path):
    auth = _auth(tmp_path / "auth.json")
    api = ImageCanonClient(auth)
    fake = FakeS3()
    api._s3_client = lambda: fake

    item = {
        "imageId": "img-1",
        "sourceDevice": "CAM_123",
        "datePath": "20261219/12",
        "extName": "JPG",
        "analysisStatus": "analyzed",
        "originalExists": 1,
    }
    url, zone = api.get_download_url(item)

    assert zone == "expand_original"
    assert url == "https://bucket.example/images/expand_original/user/CAM_123/20261219/12/img-1.JPG"
    assert fake.params == {
        "Bucket": "bucket-expand",
        "Key": "images/expand_original/user/CAM_123/20261219/12/img-1.JPG",
    }


def test_presign_none_uses_original_zone(tmp_path: Path):
    auth = _auth(tmp_path / "auth.json")
    api = ImageCanonClient(auth)
    fake = FakeS3()
    api._s3_client = lambda: fake

    item = {
        "imageId": "img-2",
        "sourceDevice": "CAM_123",
        "datePath": "20261219/12",
        "extName": "CR3",
        "analysisStatus": "none",
    }
    url, zone = api.get_download_url(item)

    assert zone == "original"
    assert fake.params["Key"] == "images/original/user/CAM_123/20261219/12/img-2.CR3"


def test_presign_analyzing_uses_extra_large_zone(tmp_path: Path):
    auth = _auth(tmp_path / "auth.json")
    api = ImageCanonClient(auth)
    fake = FakeS3()
    api._s3_client = lambda: fake

    item = {
        "imageId": "img-3",
        "sourceDevice": "CAM_123",
        "datePath": "20261219/12",
        "extName": "CR3",
        "analysisStatus": "analyzing",
    }
    url, zone = api.get_download_url(item)

    assert zone == "extra_large"
    assert fake.params["Key"] == "images/preview/user/CAM_123/20261219/12/img-3.jpg"