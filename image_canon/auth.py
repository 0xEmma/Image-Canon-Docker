"""Authentication storage and refresh for the image.canon client.

The web application stores its session in cookies such as ``ihub.user.v0``.
That JSON contains the Canon ID ID token and temporary AWS credentials used to
sign requests to the image.canon API gateway.  We keep the same information in
a local JSON file, with permissions ``600``.
"""

from __future__ import annotations

import base64
import json
import os
import secrets
import time
import urllib.parse
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Dict, Optional

DEFAULT_REGION = "eu-west-1"


class AuthError(RuntimeError):
    """The session is missing, invalid, or needs a fresh login."""


@dataclass
class Auth:
    path: Path
    user: Dict[str, Any]
    cookies: Dict[str, str] = field(default_factory=dict)
    bucket: Dict[str, Any] = field(default_factory=lambda: {"region_code": DEFAULT_REGION})
    saved_at: Optional[str] = None

    def save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "version": 1,
            "saved_at": self.saved_at or _now_iso(),
            "user": self.user,
            "cookies": self.cookies,
            "bucket": self.bucket,
        }
        self.saved_at = payload["saved_at"]
        tmp = self.path.with_name(self.path.name + ".tmp")
        tmp.write_text(json.dumps(payload, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
        try:
            os.chmod(tmp, 0o600)
        except OSError:
            pass
        os.replace(tmp, self.path)
        try:
            os.chmod(self.path, 0o600)
        except OSError:
            pass


def _now_iso() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def _b64url_decode(segment: str) -> bytes:
    padding = "=" * (-len(segment) % 4)
    return base64.urlsafe_b64decode(segment + padding)


def jwt_payload(id_token: str) -> Dict[str, Any]:
    """Decode the payload of a JWT without verifying its signature.

    This is only used to read the expiry/subject for logging and refresh
    decisions.  The token is still validated by Canon/STS when it is used.
    """

    parts = id_token.split(".")
    if len(parts) != 3:
        raise AuthError("Not a JWT-like ID token")
    try:
        payload = json.loads(_b64url_decode(parts[1]).decode("utf-8"))
    except Exception as exc:  # pragma: no cover - malformed token
        raise AuthError("Could not decode ID token payload") from exc
    if not isinstance(payload, dict):
        raise AuthError("ID token payload is not an object")
    return payload


def id_token_expiry_ms(id_token: str) -> int:
    payload = jwt_payload(id_token)
    exp = payload.get("exp")
    if isinstance(exp, (int, float)):
        return int(exp * 1000)
    return 0


def user_token_time_ms(user: Dict[str, Any]) -> int:
    value = user.get("token_timeStamp")
    if isinstance(value, (int, float)):
        return int(value)
    return 0


def needs_refresh(auth: Auth, skew_ms: int = 5 * 60 * 1000) -> bool:
    expiry = id_token_expiry_ms(auth.user.get("idToken", ""))
    if expiry <= 0:
        expiry = user_token_time_ms(auth.user)
    return (time.time() * 1000) + skew_ms >= expiry


def _cookie_json(cookies: Dict[str, str], name: str) -> Optional[Dict[str, Any]]:
    raw = cookies.get(name)
    if raw is None:
        return None
    for candidate in (raw, urllib.parse.unquote(raw)):
        try:
            value = json.loads(candidate)
            if isinstance(value, dict):
                return value
        except Exception:
            continue
    return None


def _update_user_cookie(auth: Auth) -> None:
    """Mirror the refreshed user data into the ihub.user.v0 cookie.

    The API sends the ID token in the ``userid`` header, but the browser
    session cookie is part of the saved session.  Leaving it stale means later
    logins/refreshes depend on an old token, so update it in the same encoding
    the original cookie used.
    """

    name = "ihub.user.v0"
    raw = auth.cookies.get(name)
    if raw is None:
        return
    quoted = False
    try:
        json.loads(raw)
    except Exception:
        try:
            json.loads(urllib.parse.unquote(raw))
        except Exception:
            return
        quoted = True
    new_raw = json.dumps(auth.user, separators=(",", ":"), ensure_ascii=False)
    auth.cookies[name] = urllib.parse.quote(new_raw, safe="") if quoted else new_raw


def _env_auth_json() -> Optional[str]:
    """Return auth JSON from AUTH_JSON / AUTH_JSON_B64, if set."""

    raw = os.environ.get("AUTH_JSON") or os.environ.get("IMAGE_CANON_AUTH_JSON")
    if raw:
        return raw

    encoded = os.environ.get("AUTH_JSON_B64") or os.environ.get(
        "IMAGE_CANON_AUTH_JSON_B64"
    )
    if encoded:
        try:
            return base64.b64decode(encoded).decode("utf-8")
        except Exception as exc:
            raise AuthError("AUTH_JSON_B64 is not valid base64") from exc
    return None


def auth_from_cookie(
    user_cookie: Dict[str, Any],
    cookies: Dict[str, str],
    path: Path,
) -> Auth:
    if not user_cookie.get("idToken"):
        raise AuthError("ihub.user.v0 cookie does not contain an idToken")
    if not user_cookie.get("Credentials", {}).get("AccessKeyId"):
        raise AuthError("ihub.user.v0 cookie does not contain AWS credentials")

    bucket = _cookie_json(cookies, "ihub.iHubBucketInfo.v0") or {}
    if not bucket.get("region_code"):
        bucket = {"region_code": DEFAULT_REGION}
    return Auth(
        path=path,
        user=user_cookie,
        cookies=dict(cookies),
        bucket=bucket,
        saved_at=_now_iso(),
    )


def _auth_from_payload(raw: Any, path: Path) -> Auth:
    if not isinstance(raw, dict):
        raise AuthError(f"Auth file is not a JSON object: {path}")

    user = raw.get("user") or {}
    if not user.get("idToken"):
        raise AuthError(f"Auth file has no idToken: {path}")
    if not (user.get("Credentials") or {}).get("AccessKeyId"):
        raise AuthError(f"Auth file has no AWS credentials: {path}")

    cookies = raw.get("cookies") or {}
    if not isinstance(cookies, dict):
        cookies = {}
    bucket = raw.get("bucket") or {}
    if not bucket.get("region_code"):
        bucket = {"region_code": DEFAULT_REGION}
    return Auth(
        path=path,
        user=user,
        cookies={str(k): str(v) for k, v in cookies.items()},
        bucket=bucket,
        saved_at=raw.get("saved_at"),
    )


def _load_auth_file(path: Path) -> Auth:
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError as exc:
        raise AuthError(f"Auth file not found: {path}") from exc
    except json.JSONDecodeError as exc:
        raise AuthError(f"Auth file is not valid JSON: {path}") from exc
    return _auth_from_payload(raw, path)


def load_auth(path: Path) -> Auth:
    if path.exists():
        return _load_auth_file(path)

    env_raw = _env_auth_json()
    if not env_raw:
        raise AuthError(
            f"Auth file not found: {path}. Set AUTH_FILE to a mounted auth file, "
            "or provide AUTH_JSON / AUTH_JSON_B64 for a headless deploy."
        )

    candidates = [
        path,
        Path(os.environ.get("IMAGE_CANON_AUTH_FALLBACK", "/tmp/image-canon-auth.json")),
    ]
    last_error: Optional[OSError] = None
    for candidate in candidates:
        try:
            candidate.parent.mkdir(parents=True, exist_ok=True)
            candidate.write_text(env_raw, encoding="utf-8")
            try:
                os.chmod(candidate, 0o600)
            except OSError:
                pass
            return _load_auth_file(candidate)
        except OSError as exc:
            last_error = exc

    raise AuthError(
        f"AUTH_JSON is set but no writable auth file was available: {last_error}"
    )


def refresh_session(auth: Auth, api: Any) -> None:
    """Refresh the ID token and temporary AWS credentials.

    ``api`` must provide ``refresh_token(id_token, nonce)`` and
    ``sts_credentials(id_token)``.  The nonce is deliberately fresh on every
    call: the web client creates a new one for every refresh.
    Raises ``AuthError`` when the session is rejected and ``ApiError`` when the
    request failed in a way that may succeed on a later attempt.
    """

    from .api import ApiError  # imported here because api imports this module

    if not auth.user.get("idToken"):
        raise AuthError("Missing idToken; please log in again")

    nonce = secrets.token_hex(16)
    try:
        refreshed = api.refresh_token(auth.user["idToken"], nonce)
    except (ApiError, AuthError) as exc:
        # Both carry sanitized messages; keep the type so callers can retry.
        raise type(exc)(f"Could not refresh token: {exc}") from None
    except Exception as exc:
        raise AuthError(f"Could not refresh token ({type(exc).__name__})") from None

    new_id_token = refreshed.get("idToken")
    if not new_id_token:
        raise AuthError("Token refresh did not return an idToken; please log in again")

    try:
        credentials = api.sts_credentials(new_id_token)
    except (ApiError, AuthError) as exc:
        # Both carry sanitized messages; keep the type so callers can retry.
        raise type(exc)(f"Could not get temporary AWS credentials: {exc}") from None
    except Exception as exc:
        raise AuthError(f"Could not get temporary AWS credentials ({type(exc).__name__})") from None

    auth.user["idToken"] = new_id_token
    auth.user["Credentials"] = credentials
    auth.user["token_timeStamp"] = id_token_expiry_ms(new_id_token)
    _update_user_cookie(auth)
    sync_cookies = getattr(api, "sync_auth_cookies", None)
    if callable(sync_cookies):
        sync_cookies(auth)
    auth.saved_at = _now_iso()
    auth.save()