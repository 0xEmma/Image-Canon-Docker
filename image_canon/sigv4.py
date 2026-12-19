"""Minimal AWS SigV4 request signing for the image.canon API.

The web client signs its API Gateway requests with temporary AWS credentials
obtained from STS AssumeRoleWithWebIdentity.  This module implements just the
parts of SigV4 that are needed for those requests.
"""

from __future__ import annotations

import datetime
import hashlib
import hmac
import urllib.parse
from typing import Dict, Iterable, Mapping, Optional


def _hmac_sha256(key: bytes, message: str) -> bytes:
    return hmac.new(key, message.encode("utf-8"), hashlib.sha256).digest()


def _sha256_hex(message: str) -> str:
    return hashlib.sha256(message.encode("utf-8")).hexdigest()


def _canonical_uri(path: str) -> str:
    # AWS expects each path segment to be percent-encoded, but "/" separators
    # must remain.  quote() with safe="/" does that.
    return urllib.parse.quote(path, safe="/~")


def _canonical_query(query: str) -> str:
    if not query:
        return ""
    pairs: list[tuple[str, str]] = []
    for part in query.split("&"):
        if not part:
            continue
        key, _, value = part.partition("=")
        pairs.append((urllib.parse.unquote_plus(key), urllib.parse.unquote_plus(value)))
    pairs.sort(key=lambda item: (item[0], item[1]))
    return "&".join(
        f"{urllib.parse.quote(k, safe='~')}={urllib.parse.quote(v, safe='~')}"
        for k, v in pairs
    )


def sign_request(
    method: str,
    url: str,
    headers: Mapping[str, str],
    body: str,
    access_key: str,
    secret_key: str,
    session_token: str | None,
    region: str = "eu-west-1",
    service: str = "execute-api",
    signed_headers: Optional[Iterable[str]] = None,
    timestamp: Optional[datetime.datetime] = None,
) -> Dict[str, str]:
    """Return a copy of *headers* containing SigV4 authentication.

    ``body`` must already be the exact bytes/string that will be sent, because
    its SHA-256 is part of the canonical request.

    The web app signs only ``content-type``, ``host``, ``x-amz-date`` and
    ``x-amz-security-token``; it sends ``userid``/``X-Ihub-User-Region``/``ihubclient``
    unsigned.  Pass those header names in *signed_headers* to match the web app
    exactly.  By default every header is signed.
    """

    parsed = urllib.parse.urlparse(url)
    host = parsed.netloc
    path = _canonical_uri(parsed.path or "/")
    query = _canonical_query(parsed.query)

    timestamp = timestamp or datetime.datetime.now(datetime.timezone.utc)
    amz_date = timestamp.strftime("%Y%m%dT%H%M%SZ")
    date_stamp = timestamp.strftime("%Y%m%d")

    lowered: Dict[str, str] = {}
    for key, value in headers.items():
        lowered[key.lower()] = value.strip()
    lowered["host"] = host
    lowered["x-amz-date"] = amz_date
    if session_token:
        lowered["x-amz-security-token"] = session_token

    # The web app signs only these headers; userid and X-Ihub-User-Region are
    # sent unsigned.  Matching that set exactly avoids signature mismatches on
    # API Gateways that expect the web client's SignedHeaders string.
    if signed_headers is None:
        signed_names = set(lowered)
    else:
        signed_names = {name.lower() for name in signed_headers}
        missing = sorted(signed_names - set(lowered))
        if missing:
            raise ValueError(f"Signed headers missing from request: {missing}")

    # Header names are sorted; values are trimmed and joined for multi-value
    # headers.  We do not have multi-value headers in this client.
    signed_headers_str = ";".join(sorted(signed_names))
    canonical_headers = "".join(
        f"{name}:{lowered[name]}\n" for name in sorted(signed_names)
    )

    payload_hash = _sha256_hex(body)
    canonical_request = "\n".join(
        [method.upper(), path, query, canonical_headers, signed_headers_str, payload_hash]
    )
    scope = f"{date_stamp}/{region}/{service}/aws4_request"
    string_to_sign = "\n".join(
        [
            "AWS4-HMAC-SHA256",
            amz_date,
            scope,
            _sha256_hex(canonical_request),
        ]
    )

    k_date = _hmac_sha256(("AWS4" + secret_key).encode("utf-8"), date_stamp)
    k_region = _hmac_sha256(k_date, region)
    k_service = _hmac_sha256(k_region, service)
    k_signing = _hmac_sha256(k_service, "aws4_request")
    signature = hmac.new(
        k_signing, string_to_sign.encode("utf-8"), hashlib.sha256
    ).hexdigest()

    result = dict(lowered)
    result["authorization"] = (
        f"AWS4-HMAC-SHA256 Credential={access_key}/{scope}, "
        f"SignedHeaders={signed_headers_str}, Signature={signature}"
    )
    return result