from __future__ import annotations

import base64
import json
import os
import time

import pytest

from image_canon.auth import AuthError, load_auth
from mock_server import _jwt


def _payload() -> dict:
    return {
        "version": 1,
        "user": {
            "token_timeStamp": int(time.time()) + 3600,
            "idToken": _jwt(3600),
            "Credentials": {
                "AccessKeyId": "dummy-access",
                "SecretAccessKey": "dummy-secret",
                "SessionToken": "dummy-session",
            },
        },
        "cookies": {},
        "bucket": {"region_code": "eu-west-1"},
    }


def test_auth_json_b64_env_is_written_and_loaded(tmp_path, monkeypatch):
    auth_path = tmp_path / "nested" / "auth.json"
    encoded = base64.b64encode(json.dumps(_payload()).encode()).decode()
    monkeypatch.setenv("AUTH_JSON_B64", encoded)
    monkeypatch.delenv("AUTH_JSON", raising=False)

    auth = load_auth(auth_path)

    assert auth.user["idToken"]
    assert auth_path.is_file()
    if os.name == "posix":
        assert auth_path.stat().st_mode & 0o600 == 0o600


def test_auth_json_plain_env_is_loaded(tmp_path, monkeypatch):
    auth_path = tmp_path / "auth.json"
    monkeypatch.setenv("AUTH_JSON", json.dumps(_payload()))
    monkeypatch.delenv("AUTH_JSON_B64", raising=False)

    auth = load_auth(auth_path)

    assert auth.user["idToken"]


def test_missing_auth_without_env_raises(tmp_path, monkeypatch):
    monkeypatch.delenv("AUTH_JSON", raising=False)
    monkeypatch.delenv("AUTH_JSON_B64", raising=False)

    with pytest.raises(AuthError):
        load_auth(tmp_path / "missing.json")


def test_existing_file_wins_over_env(tmp_path, monkeypatch):
    auth_path = tmp_path / "auth.json"
    original = _payload()["user"]["idToken"]
    auth_path.write_text(json.dumps(_payload()), encoding="utf-8")

    other = _payload()
    other["user"]["idToken"] = _jwt(120)
    monkeypatch.setenv(
        "AUTH_JSON_B64", base64.b64encode(json.dumps(other).encode()).decode()
    )

    auth = load_auth(auth_path)
    assert auth.user["idToken"] == original