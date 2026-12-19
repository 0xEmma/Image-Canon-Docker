"""Tiny mock of the image.canon API used by the test-suite.

It serves both the nested shape used by older clients and the flat shape used
by the current web API.
"""

from __future__ import annotations

import base64
import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Dict, List, Optional
from urllib.parse import urlparse

ITEMS_TEMPLATE = [
    {
        "imgInfo": {
            "contentId": "img-001",
            "extName": "JPG",
            "contentLength": 17,
            "originalExists": True,
            "shootingTime": "2026-12-01T10:00:00Z",
            "links": {
                "original": "__BASE__/files/img-001.jpg",
                "download": "__BASE__/files/img-001-preview.jpg",
                "largeThumbnail": "__BASE__/files/img-001-thumb.jpg",
            },
        }
    },
    {
        "imgInfo": {
            "contentId": "img-002",
            "extName": "CR3",
            "contentLength": 15,
            "originalExists": False,
            "shootingTime": "2026-12-02T11:30:00Z",
            "links": {
                "download": "__BASE__/files/img-002-preview.jpg",
                "largeThumbnail": "__BASE__/files/img-002-thumb.jpg",
            },
        }
    },
    {
        "imgInfo": {
            "contentId": "img-003",
            "extName": "MP4",
            "contentLength": 20,
            "originalExists": True,
            "shootingTime": "2026-12-03T09:15:00Z",
            "links": {
                "original": "__BASE__/files/img-003.mp4",
                "download": "__BASE__/files/img-003-preview.mp4",
            },
        }
    },
    {
        # The real getFileList response is flat: imageId/sourceDevice/datePath
        # plus the image metadata, with no imgInfo wrapper.
        "imageId": "img-004",
        "sourceDevice": "CAM_004",
        "datePath": "20261204/14",
        "extName": "JPG",
        "contentLength": 22,
        "originalExists": True,
        "shootingTime": "2026-12-04T14:00:00Z",
        "links": {
            "original": "__BASE__/files/img-004.jpg",
            "download": "__BASE__/files/img-004-preview.jpg",
        },
    },
]

FILE_BYTES = {
    "img-001.jpg": b"\xff\xd8\xff\xe0" + b"original-jpeg",
    "img-001-preview.jpg": b"\xff\xd8\xff\xe0" + b"preview-jpeg",
    "img-001-thumb.jpg": b"\xff\xd8\xff\xe0" + b"thumb-jpeg",
    "img-002-preview.jpg": b"\xff\xd8\xff\xe0" + b"preview-cr3",
    "img-002-thumb.jpg": b"\xff\xd8\xff\xe0" + b"thumb-cr3",
    "img-003.mp4": b"\x00\x00\x00\x18ftyp" + b"original-mp4",
    "img-003-preview.mp4": b"\x00\x00\x00\x18ftyp" + b"preview-mp4",
    "img-004.jpg": b"\xff\xd8\xff\xe0" + b"original-flat-jpeg",
    "img-004-preview.jpg": b"\xff\xd8\xff\xe0" + b"preview-flat-jpeg",
}


def _jwt(exp_in_seconds: int) -> str:
    def make(payload: Dict[str, Any]) -> str:
        raw = json.dumps(payload, separators=(",", ":")).encode()
        return base64.urlsafe_b64encode(raw).decode().rstrip("=")

    header = make({"alg": "none", "typ": "JWT"})
    body = make({"sub": "test-user", "exp": int(__import__("time").time()) + exp_in_seconds})
    return f"{header}.{body}.signature"


class MockServer:
    def __init__(self) -> None:
        self.items: List[Dict[str, Any]] = []
        self.refresh_count = 0
        self.requests: List[Dict[str, Any]] = []
        self._server: Optional[ThreadingHTTPServer] = None
        self._thread: Optional[threading.Thread] = None
        self.base_url = ""

    def start(self) -> "MockServer":
        server = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, fmt: str, *args: Any) -> None:  # noqa: A003
                return

            def _record(
                self,
                method: str,
                path: str,
                headers: Any,
                body: Any,
            ) -> None:
                server.requests.append(
                    {
                        "method": method,
                        "path": path,
                        "headers": {key.lower(): value for key, value in headers.items()},
                        "body": body,
                    }
                )

            def _send_json(self, code: int, payload: Dict[str, Any]) -> None:
                body = json.dumps(payload).encode()
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_GET(self) -> None:  # noqa: N802
                parsed = urlparse(self.path)
                self._record("GET", parsed.path, self.headers, "")
                if parsed.path == "/getBucketInfo":
                    # The real bucket is in us-east-1; its region code is "2".
                    # The API Gateway itself remains in eu-west-1.
                    self._send_json(
                        200,
                        {"region": "us-east-1", "region_code": "2"},
                    )
                    return
                if parsed.path.startswith("/files/"):
                    name = parsed.path.split("/")[-1]
                    body = FILE_BYTES.get(name, b"not found")
                    self.send_response(200 if body != b"not found" else 404)
                    self.send_header("Content-Type", "application/octet-stream")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                    return
                self._send_json(404, {"message": "not found"})

            def do_POST(self) -> None:  # noqa: N802
                parsed = urlparse(self.path)
                length = int(self.headers.get("Content-Length", "0"))
                raw = self.rfile.read(length) if length else b"{}"
                try:
                    body = json.loads(raw or b"{}")
                except json.JSONDecodeError:
                    body = {}
                self._record("POST", parsed.path, self.headers, body)

                if parsed.path == "/refreshTokenWeb":
                    server.refresh_count += 1
                    self._send_json(
                        200,
                        {"idToken": _jwt(3600), "state": ""},
                    )
                    return

                if parsed.path == "/getFileList":
                    cursor = body.get("LastEvaluatedKey")
                    limit = min(int(body.get("limit", 100)), 2)
                    if not cursor:
                        offset = 0
                    else:
                        offset = int(cursor.get("offset", 0))
                    page = server.items[offset : offset + limit]
                    next_offset = offset + len(page)
                    payload: Dict[str, Any] = {"Items": page}
                    if next_offset < len(server.items):
                        payload["LastEvaluatedKey"] = {"offset": next_offset}
                    self._send_json(200, payload)
                    return

                self._send_json(404, {"message": "not found"})

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.base_url = f"http://127.0.0.1:{self._server.server_address[1]}"
        self.items = json.loads(
            json.dumps(ITEMS_TEMPLATE).replace("__BASE__", self.base_url)
        )
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
        self._thread.start()
        return self

    def stop(self) -> None:
        if self._server is not None:
            self._server.shutdown()
            self._server.server_close()
        if self._thread is not None:
            self._thread.join(timeout=2)


if __name__ == "__main__":
    import time

    server = MockServer().start()
    print(server.base_url, flush=True)
    try:
        while True:
            time.sleep(3600)
    except KeyboardInterrupt:
        server.stop()