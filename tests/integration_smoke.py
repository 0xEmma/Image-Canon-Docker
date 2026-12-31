"""End-to-end smoke test using the runtime image and the mock API."""

from __future__ import annotations

import json
import sys
import tempfile
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from mock_server import MockServer, _jwt  # noqa: E402

from image_canon.cli import main as cli_main  # noqa: E402


def run_once(base_url: str, auth_path: Path, downloads: Path) -> int:
    return cli_main(
        [
            "sync",
            "--once",
            "--api-base",
            base_url,
            "--auth-file",
            str(auth_path),
            "--download-dir",
            str(downloads),
        ]
    )


def main() -> int:
    tmp = Path(tempfile.mkdtemp(prefix="image-canon-smoke-"))
    auth_path = tmp / "auth.json"
    downloads = tmp / "downloads"
    auth_path.write_text(
        json.dumps(
            {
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
            },
            indent=2,
        ),
        encoding="utf-8",
    )

    server = MockServer().start()
    try:
        assert run_once(server.base_url, auth_path, downloads) == 0
        assert run_once(server.base_url, auth_path, downloads) == 0
        assert cli_main(
            ["status", "--auth-file", str(auth_path), "--download-dir", str(downloads)]
        ) == 0
    finally:
        server.stop()

    files = sorted(
        str(path.relative_to(downloads))
        for path in downloads.rglob("*")
        if path.is_file()
    )
    assert "manifest.json" in files
    media = [path for path in files if path != "manifest.json"]
    assert len(media) == 3, media
    print("integration ok:", media)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
