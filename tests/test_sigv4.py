import datetime
import json

import botocore.auth as botoauth
from botocore.auth import SigV4Auth
from botocore.awsrequest import AWSRequest
from botocore.credentials import Credentials

from image_canon.sigv4 import sign_request

FIXED_TIMESTAMP = datetime.datetime(2026, 12, 19, 13, 0, 0, tzinfo=datetime.timezone.utc)


def _headers():
    return {
        "ihubclient": "web_2.2",
        "Content-Type": "application/json",
        "userid": "test-id-token",
        "X-Ihub-User-Region": "eu-west-1",
    }


def _fixed_clock():
    """Pin Botocore's clock so it can be compared to a fixed signer timestamp."""
    original = botoauth.get_current_datetime
    botoauth.get_current_datetime = lambda: FIXED_TIMESTAMP
    return original


def _restore_clock(original):
    import botocore.auth as current

    current.get_current_datetime = original


def _botocore_sign(headers):
    credentials = Credentials(
        "AKIDEXAMPLE",
        "secret-key",
        "session-token",
    )
    original = _fixed_clock()
    try:
        request = AWSRequest(
            method="POST",
            url="https://prd-fe-api.ihub.image.canon/getFileList",
            data=json.dumps(
                {
                    "filterName1": "all",
                    "filterValue1": "all",
                    "filterName2": "",
                    "filterValue2": "",
                    "limit": 100,
                },
                separators=(",", ":"),
            ),
            headers=headers,
        )
        SigV4Auth(credentials, "execute-api", "eu-west-1").add_auth(request)
        return request.headers["Authorization"]
    finally:
        _restore_clock(original)


def test_sigv4_matches_botocore_for_post():
    body = json.dumps(
        {
            "filterName1": "all",
            "filterValue1": "all",
            "filterName2": "",
            "filterValue2": "",
            "limit": 100,
        },
        separators=(",", ":"),
    )
    ours = sign_request(
        "POST",
        "https://prd-fe-api.ihub.image.canon/getFileList",
        _headers(),
        body,
        "AKIDEXAMPLE",
        "secret-key",
        "session-token",
        region="eu-west-1",
        service="execute-api",
        timestamp=FIXED_TIMESTAMP,
    )
    botocore_auth = _botocore_sign(_headers())
    assert botocore_auth == ours["authorization"]
    assert ours["x-amz-security-token"] == "session-token"


def test_signature_changes_with_body():
    url = "https://prd-fe-api.ihub.image.canon/getFileList"
    headers = _headers()
    first = sign_request(
        "POST",
        url,
        headers,
        json.dumps({"a": 1}, separators=(",", ":")),
        "AKIDEXAMPLE",
        "secret-key",
        None,
        timestamp=FIXED_TIMESTAMP,
    )
    second = sign_request(
        "POST",
        url,
        headers,
        json.dumps({"a": 2}, separators=(",", ":")),
        "AKIDEXAMPLE",
        "secret-key",
        None,
        timestamp=FIXED_TIMESTAMP,
    )
    assert first["authorization"] != second["authorization"]


def test_sigv4_web_signed_headers_matches_botocore():
    """The web app signs only content-type/host/date/session-token."""
    url = "https://prd-fe-api.ihub.image.canon/getFileList"
    body = json.dumps(
        {
            "filterName1": "all",
            "filterValue1": "all",
            "filterName2": "",
            "filterValue2": "",
            "limit": 100,
        },
        separators=(",", ":"),
    )
    headers = _headers()
    signed = ("content-type", "host", "x-amz-date", "x-amz-security-token")
    ours = sign_request(
        "POST",
        url,
        headers,
        body,
        "AKIDEXAMPLE",
        "secret-key",
        "session-token",
        region="eu-west-1",
        service="execute-api",
        signed_headers=signed,
        timestamp=FIXED_TIMESTAMP,
    )
    signed_list = ours["authorization"].split("SignedHeaders=")[1].split(",")[0]
    assert signed_list == "content-type;host;x-amz-date;x-amz-security-token"
    # userid / X-Ihub-User-Region / ihubclient are sent unsigned.
    for unsigned in ("userid", "X-Ihub-User-Region", "ihubclient"):
        assert unsigned.lower() not in signed_list

    # Changing an unsigned header must not change the signature.
    other_headers = _headers()
    other_headers["userid"] = "a-different-id-token"
    other = sign_request(
        "POST",
        url,
        other_headers,
        body,
        "AKIDEXAMPLE",
        "secret-key",
        "session-token",
        region="eu-west-1",
        service="execute-api",
        signed_headers=signed,
        timestamp=FIXED_TIMESTAMP,
    )
    assert other["authorization"] == ours["authorization"]

    # Changing a signed header must change the signature.
    changed_type = _headers()
    changed_type["Content-Type"] = "application/json; charset=utf-8"
    changed = sign_request(
        "POST",
        url,
        changed_type,
        body,
        "AKIDEXAMPLE",
        "secret-key",
        "session-token",
        region="eu-west-1",
        service="execute-api",
        signed_headers=signed,
        timestamp=FIXED_TIMESTAMP,
    )
    assert changed["authorization"] != ours["authorization"]

    # Botocore, given only the signed headers, must produce the same signature.
    assert _botocore_sign(
        {
            "Content-Type": "application/json",
            "X-Amz-Security-Token": "session-token",
        }
    ) == ours["authorization"]