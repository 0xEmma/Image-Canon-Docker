from __future__ import annotations

import json
import time
import urllib.parse
from pathlib import Path

from image_canon import cli
from image_canon.auth import Auth, _cookie_json, id_token_expiry_ms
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
        bucket={"region_code": "eu-west-1"},
    )


def test_refresh_if_needed_refreshes_expired_token(tmp_path: Path):
    auth = _auth(tmp_path / "auth.json")
    new_token = _jwt(3600)

    class FakeApi:
        def refresh_token(self, id_token, nonce):
            assert id_token == old_token
            assert nonce
            return {"idToken": new_token, "state": ""}

        def sts_credentials(self, id_token):
            assert id_token == new_token
            return {
                "AccessKeyId": "new-access",
                "SecretAccessKey": "new-secret",
                "SessionToken": "new-session",
            }

    auth.user["idToken"] = _jwt(-60)
    old_token = auth.user["idToken"]
    auth.cookies["ihub.user.v0"] = urllib.parse.quote(
        json.dumps(
            {"idToken": old_token, "Credentials": auth.user["Credentials"]},
            separators=(",", ":"),
        ),
        safe="",
    )
    cli._refresh_if_needed(auth, FakeApi())

    cookie = _cookie_json(auth.cookies, "ihub.user.v0")
    assert cookie is not None
    assert cookie["idToken"] == new_token

    assert id_token_expiry_ms(auth.user["idToken"]) > time.time() * 1000
    assert auth.user["Credentials"]["AccessKeyId"] == "new-access"


def test_daemon_retries_after_transient_refresh_failure(tmp_path, monkeypatch):
    attempts = []

    def refresh(_auth_value, _api):
        attempts.append(1)
        if len(attempts) == 1:
            raise cli.ApiError("Could not refresh token: request failed")
        raise cli.AuthError("stop the daemon")

    monkeypatch.setattr(cli, "load_auth", lambda _path: _auth(tmp_path / "auth.json"))
    monkeypatch.setattr(cli, "_refresh_if_needed", refresh)
    monkeypatch.setattr(cli.signal, "signal", lambda *_: None)
    args = cli.build_parser().parse_args(["sync", "--interval", "0"])
    args.auth_file = tmp_path / "auth.json"
    args.download_dir = tmp_path / "downloads"

    assert cli._run_daemon(args) == 1
    assert len(attempts) == 2
