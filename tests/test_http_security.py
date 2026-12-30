import logging
import threading
import traceback
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest
import requests

from image_canon.api import ApiError, ImageCanonClient, sts_credentials
from image_canon.auth import AuthError, refresh_session
from image_canon.downloader import Downloader
from test_sync import _auth


@pytest.mark.parametrize("status", [400, 307])
def test_signed_request_keeps_secrets_out_of_diagnostics(tmp_path, caplog, status):
    secret = "synthetic-response-secret"
    paths = []

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            paths.append(self.path)
            self.rfile.read(int(self.headers["Content-Length"]))
            self.send_response(status)
            self.send_header("Set-Cookie", f"session={secret}")
            self.send_header("Content-Length", str(len(secret)))
            if status == 307:
                self.send_header("Location", "/unexpected")
            self.end_headers()
            self.wfile.write(secret.encode())

        def log_message(self, *_):
            pass

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            auth = _auth(tmp_path / "auth.json")
            api = ImageCanonClient(
                auth, api_base=f"http://127.0.0.1:{server.server_port}", debug=True
            )
            with caplog.at_level(logging.DEBUG, logger="image_canon.api"):
                with pytest.raises(ApiError) as caught:
                    api._signed_request("POST", "getFileList", {"cursor": secret})
        finally:
            server.shutdown()
            thread.join()

    assert paths == ["/getFileList"]
    assert secret not in caplog.text
    assert secret not in "".join(traceback.format_exception(caught.value))
    assert auth.user["idToken"] not in caplog.text


def test_sts_sends_token_in_body_and_suppresses_transport_error(monkeypatch):
    secret = "synthetic-id-token"

    def post(url, **kwargs):
        assert secret not in url
        assert kwargs["data"]["WebIdentityToken"] == secret
        assert kwargs["allow_redirects"] is False
        raise requests.ConnectionError(secret)

    monkeypatch.setattr(requests, "post", post)
    with pytest.raises(ApiError) as caught:
        sts_credentials(secret)
    assert secret not in "".join(traceback.format_exception(caught.value))


@pytest.mark.parametrize(
    "status, expected",
    [(None, ApiError), (503, ApiError), (401, AuthError)],
)
def test_refresh_failure_keeps_its_cause(tmp_path, monkeypatch, status, expected):
    auth = _auth(tmp_path / "auth.json")
    api = ImageCanonClient(auth)

    def post(url, **kwargs):
        if status is None:
            raise requests.ConnectionError("synthetic-secret")
        response = requests.Response()
        response.status_code = status
        return response

    monkeypatch.setattr(api.session, "post", post)
    with pytest.raises(expected) as caught:
        refresh_session(auth, api)
    message = str(caught.value)
    assert message.startswith("Could not refresh token: ")
    assert (str(status) if status else "request failed") in message
    assert "synthetic-secret" not in message


@pytest.mark.parametrize("item_count", [1, 2])
def test_link_failure_names_the_item(tmp_path, caplog, monkeypatch, item_count):
    auth = _auth(tmp_path / "auth.json")
    api = ImageCanonClient(auth)

    def fail(*_args, **_kwargs):
        raise ValueError("synthetic-secret")

    monkeypatch.setattr(api, "get_download_url", fail)
    downloader = Downloader(auth, api, tmp_path / "downloads")
    items = [{"imageId": f"item-{index}", "analysisStatus": "none"} for index in range(item_count)]
    assert downloader._download_batch(items).failed == item_count
    assert "item-0 (ValueError)" in caplog.text
    assert "synthetic-secret" not in caplog.text


def test_unexpected_error_names_the_item(tmp_path, caplog, monkeypatch):
    auth = _auth(tmp_path / "auth.json")
    downloader = Downloader(auth, ImageCanonClient(auth), tmp_path / "downloads")

    def fail(_item):
        raise KeyError("synthetic-secret")

    monkeypatch.setattr(downloader, "_process_item", fail)
    downloader._download_batch([{"imageId": "item-0"}, {"imageId": "item-1"}])
    assert "item-1 (KeyError)" in caplog.text
    assert "synthetic-secret" not in caplog.text
