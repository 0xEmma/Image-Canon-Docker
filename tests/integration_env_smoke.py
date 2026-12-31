"""Runtime-image smoke test for AUTH_JSON_B64 injection (no mounted auth file)."""

from __future__ import annotations

import base64
import json
import os
import sys
import tempfile
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from mock_server import MockServer, _jwt  # noqa: E402

from image_canon.cli import main as cli_main  # noqa: E402


def main() -> int:
    tmp = Path(tempfile.mkdtemp(prefix="image-canon-env-"))
    payload = {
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
    os.environ["AUTH_JSON_B64"] = base64.b64encode(
        json.dumps(payload).encode()
    ).decode()

    server = MockServer().start()
    try:
        rc = cli_main(
            [
                "sync",
                "--once",
                "--api-base",
                server.base_url,
                "--auth-file",
                str(tmp / "nested" / "auth.json"),
                "--download-dir",
                str(tmp / "downloads"),
            ]
        )
        assert rc == 0
    finally:
        server.stop()

    files = sorted(
        str(path.relative_to(tmp / "downloads"))
        for path in (tmp / "downloads").rglob("*")
        if path.is_file()
    )
    assert len([path for path in files if path != "manifest.json"]) == 3, files
    print("env auth integration ok:", files)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
