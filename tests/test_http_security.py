import logging
import threading
import traceback
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest
import requests

from image_canon.api import ApiError, ImageCanonClient, sts_credentials
from image_canon.auth import AuthError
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
    with pytest.raises(AuthError) as caught:
        sts_credentials(secret)
    assert secret not in "".join(traceback.format_exception(caught.value))
