"""Client for the unofficial image.canon web API.

The web application talks to an API Gateway endpoint. Requests are signed with
temporary AWS credentials from STS AssumeRoleWithWebIdentity; the Canon ID ID
token is sent in the ``userid`` header. Listings may contain direct links or
flat items; this client builds S3 keys from the listing and presigns downloads
with the temporary credentials.
"""

from __future__ import annotations

import boto3
import json
import logging
import time
import urllib.parse
import xml.etree.ElementTree as ET
from typing import Any, Dict, List, Optional, Tuple

import requests
from botocore.config import Config

from .auth import Auth, AuthError, refresh_session

log = logging.getLogger("image_canon.api")

REDACTED_HEADERS = {
    "authorization",
    "cookie",
    "set-cookie",
    "userid",
    "x-amz-security-token",
    "x-amz-credential",
    "x-amz-signature",
}


def _redact_headers(headers: Dict[str, str]) -> Dict[str, str]:
    """Return a copy with credential headers replaced by length markers."""

    redacted: Dict[str, str] = {}
    for key, value in headers.items():
        if key.lower() in REDACTED_HEADERS:
            redacted[key] = f"<redacted len={len(str(value))}>"
        else:
            redacted[key] = value
    return redacted

API_BASE = "https://prd-fe-api.ihub.image.canon"
STS_REGION = "eu-west-1"
STS_ROLE_ARN = (
    "arn:aws:iam::059254622703:role/ihub-prd-role-frontend-client"
)
IHC_CLIENT = "web_2.2"
DEFAULT_REGION = "eu-west-1"


def sts_credentials(id_token: str, timeout: int = 30) -> Dict[str, Any]:
    """Assume the frontend role using a Canon ID ID token as web identity."""

    params = {
        "Action": "AssumeRoleWithWebIdentity",
        "Version": "2011-06-15",
        "DurationSeconds": "43200",
        "RoleSessionName": "CanonID",
        "RoleArn": STS_ROLE_ARN,
        "WebIdentityToken": id_token,
    }
    response = requests.get(
        f"https://sts.{STS_REGION}.amazonaws.com/",
        params=params,
        timeout=timeout,
    )
    if response.status_code != 200:
        raise AuthError(
            f"STS returned HTTP {response.status_code}: {response.text[:300]}"
        )

    try:
        root = ET.fromstring(response.content)
    except ET.ParseError as exc:
        raise AuthError(f"Could not parse STS response: {exc}") from exc

    ns = {"s": "https://sts.amazonaws.com/doc/2011-06-15/"}
    error = root.find(".//s:Error", ns)
    if error is not None:
        code = error.findtext("s:Code", default="unknown", namespaces=ns)
        message = error.findtext("s:Message", default="", namespaces=ns)
        raise AuthError(f"STS error: {code}: {message}")

    credentials = root.find(".//s:Credentials", ns)
    if credentials is None:
        raise AuthError("STS response did not contain credentials")

    access_key = credentials.findtext("s:AccessKeyId", default="", namespaces=ns)
    secret_key = credentials.findtext("s:SecretAccessKey", default="", namespaces=ns)
    session_token = credentials.findtext("s:SessionToken", default="", namespaces=ns)
    expiration = credentials.findtext("s:Expiration", default="", namespaces=ns)

    if not access_key or not secret_key:
        raise AuthError("STS response was missing access key/secret")

    return {
        "AccessKeyId": access_key,
        "SecretAccessKey": secret_key,
        "SessionToken": session_token,
        "Expiration": expiration,
    }


class ApiError(RuntimeError):
    pass


class ImageCanonClient:
    def __init__(
        self,
        auth: Auth,
        api_base: str | None = None,
        timeout: int = 30,
        session: requests.Session | None = None,
        debug: bool = False,
    ) -> None:
        self.auth = auth
        self.api_base = (api_base or API_BASE).rstrip("/")
        self.timeout = timeout
        self.debug = debug
        self.region_code: Optional[str] = None
        self.bucket_region: Optional[str] = (auth.bucket or {}).get("region")
        self.session = session or requests.Session()
        self.session.cookies.update(auth.cookies or {})

    # ------------------------------------------------------------------ auth
    def refresh_token(self, id_token: str, nonce: str) -> Dict[str, Any]:
        """Exchange the current ID token for a fresh one.

        This endpoint is not SigV4-signed; it uses the ``userid`` header and
        session cookies, just like the web app's refreshTokenWeb call.
        """

        body = {
            "idToken": id_token,
            "nonce": nonce,
            "callFrom": "web",
        }
        raw = json_dumps(body)
        headers = {
            "ihubclient": IHC_CLIENT,
            "Content-Type": "application/json",
            "userid": id_token,
        }
        response = self.session.post(
            f"{self.api_base}/refreshTokenWeb",
            data=raw,
            headers=headers,
            timeout=self.timeout,
        )
        if response.status_code in (401, 403):
            raise AuthError(f"Token refresh rejected (HTTP {response.status_code})")
        if response.status_code >= 400:
            raise ApiError(
                f"Token refresh failed (HTTP {response.status_code}): "
                f"{_short(response.text)}"
            )
        try:
            data = response.json()
        except ValueError as exc:
            raise ApiError("Token refresh returned invalid JSON") from exc
        if not isinstance(data, dict):
            raise ApiError("Token refresh returned an unexpected response")
        return data

    def sts_credentials(self, id_token: str) -> Dict[str, Any]:
        return sts_credentials(id_token)

    def sync_auth_cookies(self, auth: Auth) -> None:
        """Mirror the saved cookies into this client's requests session."""

        self.session.cookies.update(auth.cookies or {})

    def ensure_fresh(self, force: bool = False) -> None:
        from .auth import needs_refresh

        if force or needs_refresh(self.auth):
            refresh_session(self.auth, self)

    # --------------------------------------------------------------- signing
    def _signed_request(
        self,
        method: str,
        path: str,
        body: Any = None,
    ) -> Dict[str, Any]:
        from .sigv4 import sign_request

        credentials = self.auth.user.get("Credentials") or {}
        access_key = credentials.get("AccessKeyId")
        secret_key = credentials.get("SecretAccessKey")
        session_token = credentials.get("SessionToken")
        if not access_key or not secret_key:
            raise AuthError("Missing temporary AWS credentials; please log in again")

        url = f"{self.api_base}/{path}"
        raw_body = "" if body is None else json_dumps(body)
        # The API Gateway is in eu-west-1; the bucket region code is a
        # separate header (the web app sends "" for getBucketInfo and the
        # bucket's code, e.g. "2", for object calls).
        headers = {
            "ihubclient": IHC_CLIENT,
            "Content-Type": "application/json",
            "userid": self.auth.user["idToken"],
            "X-Ihub-User-Region": self.region_code or "",
        }
        # The web app signs only content-type/host/x-amz-date/x-amz-security-token;
        # userid and X-Ihub-User-Region are sent unsigned.  Match that exactly.
        signed_headers = ["content-type", "host", "x-amz-date"]
        if session_token:
            signed_headers.append("x-amz-security-token")
        headers = sign_request(
            method=method,
            url=url,
            headers=headers,
            body=raw_body,
            access_key=access_key,
            secret_key=secret_key,
            session_token=session_token,
            region=DEFAULT_REGION,
            service="execute-api",
            signed_headers=signed_headers,
        )

        last_error: Optional[str] = None
        for attempt in range(4):
            if self.debug:
                log.debug(
                    "API request %s %s headers=%s body=%s",
                    method,
                    url,
                    _redact_headers(headers),
                    raw_body[:2000],
                )
            try:
                response = self.session.request(
                    method=method,
                    url=url,
                    data=raw_body if body is not None else None,
                    headers=headers,
                    timeout=self.timeout,
                )
            except requests.RequestException as exc:
                last_error = str(exc)
                time.sleep(1 + attempt)
                continue

            if self.debug:
                log.debug(
                    "API response %s %s status=%s headers=%s body_len=%d body=%s",
                    method,
                    url,
                    response.status_code,
                    dict(response.headers),
                    len(response.content),
                    response.text[:1000] if response.status_code >= 400 else "",
                )

            if response.status_code in (401, 403):
                raise AuthError(
                    f"API request rejected (HTTP {response.status_code}); "
                    "please log in again"
                )
            if response.status_code == 423:
                # The web client treats a locked/stale session as refreshable
                # rather than retrying the same expired credentials.
                raise AuthError(
                    "API request rejected (HTTP 423); token may be stale; refreshing"
                )
            if response.status_code == 429 or 500 <= response.status_code < 600:
                last_error = f"HTTP {response.status_code}: {_short(response.text)}"
                if response.status_code == 503 and attempt < 3:
                    time.sleep(2 ** attempt)
                    continue
                time.sleep(1 + attempt)
                continue

            if response.status_code >= 400:
                raise ApiError(
                    f"API request failed (HTTP {response.status_code}): "
                    f"{_short(response.text)}"
                )

            try:
                return response.json()
            except ValueError as exc:
                raise ApiError(
                    f"API returned non-JSON response: {_short(response.text)}"
                ) from exc

        raise ApiError(f"API request kept failing: {last_error}")

    # ---------------------------------------------------------------- calls
    def get_bucket_info(self) -> Dict[str, Any]:
        data = self._signed_request("GET", "getBucketInfo")
        region = (
            data.get("region_code")
            or (data.get("bucketInfo") or {}).get("region_code")
        )
        if not region:
            raise ApiError(f"Could not determine bucket region from: {_short(data)}")
        self.region_code = str(region)
        self.bucket_region = data.get("region") or self.bucket_region
        if isinstance(self.auth.bucket, dict):
            self.auth.bucket.update(data)
        return data

    def ensure_bucket(self) -> None:
        if self.region_code is None:
            self.get_bucket_info()

    def _s3_client(self):
        credentials = self.auth.user.get("Credentials") or {}
        access_key = credentials.get("AccessKeyId")
        secret_key = credentials.get("SecretAccessKey")
        session_token = credentials.get("SessionToken")
        if not access_key or not secret_key:
            raise AuthError("Missing temporary AWS credentials; please log in again")
        return boto3.client(
            "s3",
            region_name=self.bucket_region or "us-east-1",
            aws_access_key_id=access_key,
            aws_secret_access_key=secret_key,
            aws_session_token=session_token,
            config=Config(signature_version="s3v4", s3={"addressing_style": "virtual"}),
        )

    def _download_zone(self, info: Dict[str, Any]) -> str:
        status = str(info.get("analysisStatus") or "").lower()
        if status == "analyzed":
            return "expand_original"
        if status == "none":
            return "original"
        return "extra_large"

    def get_download_url(
        self,
        item: Dict[str, Any],
        source: str = "original",
        expires: int = 43200,
    ) -> Tuple[str, str]:
        """Return a presigned S3 URL and bucket zone for an item.

        The real getFileList items are flat and contain only imageId/extName;
        the web app builds S3 keys from the bucket info and temporary AWS
        credentials.  Mirror that here.
        """
        info = item.get("imgInfo") or item
        image_id = str(info.get("imageId") or "").strip()
        source_device = str(info.get("sourceDevice") or "").strip()
        date_path = str(info.get("datePath") or "").strip()
        key_id = str(info.get("s3KeyId") or "").strip()
        if not key_id:
            # The web app builds the S3 key as sourceDevice/datePath/imageId;
            # the raw getFileList item only exposes imageId/datePath/sourceDevice.
            key_id = (
                f"{source_device}/{date_path}/{image_id}"
                if source_device and date_path
                else image_id
            )
        ext_name = str(info.get("extName") or "").strip()
        if not key_id or not ext_name:
            raise ApiError(f"Cannot presign item without s3KeyId/extName: {_short(item)}")
        zone = self._download_zone(info) if source == "original" else source
        # The web app uses the original extension for original/expand_original,
        # but the large preview key always uses its own "jpg" extension.
        key_ext = "jpg" if zone == "extra_large" else ext_name
        bucket_info = (self.auth.bucket or {}).get(zone) or {}
        bucket = bucket_info.get("bucket")
        keybase = bucket_info.get("keybase")
        if not bucket or not keybase:
            raise ApiError(f"Bucket zone {zone!r} is missing from getBucketInfo")
        key = f"{str(keybase).strip('/')}/{key_id}.{key_ext}"
        client = self._s3_client()
        url = client.generate_presigned_url(
            "get_object",
            Params={"Bucket": bucket, "Key": key},
            ExpiresIn=expires,
        )
        return url, zone

    def get_file_list(
        self,
        cursor: Optional[Any] = None,
        limit: int = 100,
        operation: Optional[str] = None,
    ) -> Tuple[List[Dict[str, Any]], Optional[Any]]:
        body: Dict[str, Any] = {
            "filterName1": "all",
            "filterValue1": "all",
            "filterName2": "",
            "filterValue2": "",
            "limit": max(1, min(int(limit), 200)),
        }
        if cursor is not None and cursor != {} and cursor != "":
            body["LastEvaluatedKey"] = cursor
        if operation:
            body["operation"] = operation

        self.ensure_bucket()
        data = self._signed_request("POST", "getFileList", body)
        if not isinstance(data, dict):
            raise ApiError(f"Unexpected getFileList response: {_short(data)}")
        items = data.get("Items")
        if items is None:
            items = data.get("items") or []
        if not isinstance(items, list):
            raise ApiError("getFileList Items is not a list")

        next_cursor = data.get("LastEvaluatedKey")
        if next_cursor in ("", {}, None):
            next_cursor = None
        return items, next_cursor


def json_dumps(value: Any) -> str:
    return json.dumps(value, separators=(",", ":"), ensure_ascii=False)


def _short(text: str, limit: int = 500) -> str:
    text = " ".join(str(text).split())
    return text[:limit] + ("..." if len(text) > limit else "")


def redact_url(url: str) -> str:
    """Hide query-string secrets (presigned URLs) in logs."""

    if not url:
        return ""
    parsed = urllib.parse.urlsplit(url)
    return urllib.parse.urlunparse((parsed.scheme, parsed.netloc, parsed.path, "", "", ""))