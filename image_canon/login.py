"""Interactive login for image.canon.

The web app redirects to ``/logincallback`` with a Canon ID ID token.  We
capture that token, exchange it for temporary AWS credentials with STS, and
store the result in the auth file.  A browser is required because Canon ID may
use MFA/passkeys; the login cannot be completed headlessly on a fresh account.
"""

from __future__ import annotations

import argparse
import os
import sys
import time
from pathlib import Path
from typing import Any, Dict, Optional
from urllib.parse import parse_qs, urlparse

from .api import ImageCanonClient, sts_credentials
from .auth import (
    Auth,
    AuthError,
    _cookie_json,
    id_token_expiry_ms,
)

DEFAULT_AUTH = Path(
    os.environ.get("IMAGE_CANON_AUTH_FILE")
    or os.path.expanduser("~/.config/image-canon-docker/auth.json")
)


def _require_display(headless: bool) -> None:
    """Fail early with an actionable message instead of a raw Playwright crash."""

    if headless:
        return
    if os.name == "nt":
        # Playwright on Windows can open a native window; no X11/DISPLAY.
        return
    display = os.environ.get("DISPLAY", "").strip()
    if not display:
        raise AuthError(
            "Headed login needs an X11 display (DISPLAY).\n"
            "Linux: make sure X11/XWayland is running; the compose file passes "
            "DISPLAY and mounts /tmp/.X11-unix, then run:\n"
            "  xhost +local:docker\n"
            "  docker compose --profile tools run --rm login\n"
            "Windows: the container cannot open a native Windows window. Log in "
            "on the host instead (scripts/login-host.ps1), or run Docker on a "
            "Linux desktop."
        )
    if os.name == "posix":
        try:
            display_number = display.split(":")[1].split(".")[0]
        except IndexError:
            display_number = "0"
        socket_path = f"/tmp/.X11-unix/X{display_number}"
        if not os.path.exists(socket_path):
            print(
                f"Warning: DISPLAY={display} but {socket_path} is missing; "
                "the browser may fail to start.",
                file=sys.stderr,
            )


def _cookies_dict(context) -> Dict[str, str]:
    return {cookie["name"]: cookie["value"] for cookie in context.cookies()}


def _auth_from_id_token(
    id_token: str,
    state: str,
    cookies: Dict[str, str],
    auth_path: Path,
    api_base: str | None,
) -> Auth:
    credentials = sts_credentials(id_token)
    auth = Auth(
        path=auth_path,
        user={
            "token_timeStamp": id_token_expiry_ms(id_token),
            "idToken": id_token,
            "Credentials": credentials,
            "deviceLinked": True,
            "storage_signed_needed": False,
            "valid_user": True,
        },
        cookies=cookies,
        bucket={"region_code": "eu-west-1"},
    )

    client = ImageCanonClient(auth, api_base=api_base)
    try:
        auth.bucket = client.get_bucket_info()
    except Exception as exc:  # noqa: BLE001 - bucket info is not critical
        print(f"Warning: could not fetch bucket info ({exc}); using eu-west-1")
    return auth


def _accept_cookie_banner(page) -> None:
    selectors = [
        "button:has-text('Accept')",
        "button:has-text('Agree')",
        "#onetrust-accept-btn-handler",
    ]
    for selector in selectors:
        try:
            page.locator(selector).first.click(timeout=2000)
            return
        except Exception:  # noqa: BLE001
            continue


def login(
    auth_path: Path,
    headless: bool = False,
    timeout: int = 300,
    api_base: str | None = None,
) -> Auth:
    try:
        from playwright.sync_api import sync_playwright
        from playwright.sync_api import TimeoutError as PlaywrightTimeoutError
    except ImportError as exc:
        raise AuthError(
            "Playwright is not installed. Install it with:\n"
            "  python -m pip install playwright\n"
            "  python -m playwright install chromium"
        ) from exc

    auth_path.parent.mkdir(parents=True, exist_ok=True)
    _require_display(headless)

    with sync_playwright() as playwright:
        try:
            browser = playwright.chromium.launch(
                headless=headless,
                args=["--no-sandbox", "--disable-dev-shm-usage"],
            )
        except Exception as exc:
            text = str(exc)
            if "Missing X server" in text or "X server" in text or "has been closed" in text:
                raise AuthError(
                    "Headed browser could not start because there is no usable X11 "
                    "display. On Linux ensure X11/XWayland is running and that the "
                    "container can access /tmp/.X11-unix. On Windows, log in on "
                    "the host with scripts/login-host.ps1."
                ) from exc
            raise
        context = browser.new_context(
            viewport={"width": 1280, "height": 900},
            locale="en-US",
            ignore_https_errors=False,
        )
        page = context.new_page()
        try:
            print("Opening https://ihub.image.canon/ ...")
            print("Complete sign-in in the browser window (including any MFA).")
            page.goto(
                "https://ihub.image.canon/",
                wait_until="domcontentloaded",
                timeout=60_000,
            )
            _accept_cookie_banner(page)

            id_token: Optional[str] = None
            state = ""
            cookies = _cookies_dict(context)

            # The callback carries the ID token.  Wait for it, with a bounded
            # wait; if the session already exists, fall back to the user cookie.
            try:
                page.wait_for_url("**/logincallback**", timeout=30_000)
                parsed = urlparse(page.url)
                query = parse_qs(parsed.query)
                id_token = (query.get("idToken") or [None])[0]
                state = (query.get("state") or [""])[0]
            except PlaywrightTimeoutError:
                pass

            deadline = time.time() + timeout
            while time.time() < deadline and not id_token:
                cookies = _cookies_dict(context)
                user_cookie = _cookie_json(cookies, "ihub.user.v0")
                if user_cookie and user_cookie.get("idToken"):
                    auth = _auth_from_user_cookie(
                        user_cookie, cookies, auth_path, api_base
                    )
                    auth.save()
                    print(f"Saved existing session to {auth_path}")
                    return auth
                page.wait_for_timeout(500)

            if not id_token:
                raise AuthError(
                    "Login did not complete. Current page: "
                    f"{page.url}\nFinish sign-in in the browser window and try again."
                )

            cookies = _cookies_dict(context)
            auth = _auth_from_id_token(
                id_token, state, cookies, auth_path, api_base
            )
            auth.save()
            print(f"Saved login to {auth_path}")
            return auth
        finally:
            browser.close()


def _auth_from_user_cookie(
    user_cookie: Dict[str, Any],
    cookies: Dict[str, str],
    auth_path: Path,
    api_base: str | None,
) -> Auth:
    if not user_cookie.get("idToken"):
        raise AuthError("ihub.user.v0 cookie does not contain an idToken")
    if not (user_cookie.get("Credentials") or {}).get("AccessKeyId"):
        raise AuthError("ihub.user.v0 cookie does not contain AWS credentials")

    bucket = _cookie_json(cookies, "ihub.iHubBucketInfo.v0") or {}
    if not bucket.get("region_code"):
        bucket = {"region_code": "eu-west-1"}

    auth = Auth(
        path=auth_path,
        user=user_cookie,
        cookies=cookies,
        bucket=bucket,
    )
    # Validate the saved session quickly; if the bucket endpoint rejects it,
    # keep the credentials but let the daemon report the problem.
    client = ImageCanonClient(auth, api_base=api_base)
    try:
        auth.bucket = client.get_bucket_info()
    except Exception:  # noqa: BLE001
        pass
    return auth


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Log in to image.canon and save an auth file")
    parser.add_argument(
        "--auth-file",
        type=Path,
        default=Path(os.environ.get("AUTH_FILE", DEFAULT_AUTH)),
        help="Where to store the auth file (default: ~/.config/image-canon-docker/auth.json)",
    )
    parser.add_argument(
        "--headless",
        action="store_true",
        help="Run Chromium without a UI (only works if an SSO session already exists)",
    )
    parser.add_argument("--timeout", type=int, default=300, help="Seconds to wait for sign-in")
    parser.add_argument("--api-base", default=None, help="Override the API base URL (testing)")
    args = parser.parse_args(argv)

    try:
        auth = login(
            args.auth_file,
            headless=args.headless,
            timeout=args.timeout,
            api_base=args.api_base,
        )
    except AuthError as exc:
        print(f"Login failed: {exc}", file=sys.stderr)
        return 1
    except Exception as exc:  # noqa: BLE001
        print(f"Login failed: {exc}", file=sys.stderr)
        return 1

    expiry = id_token_expiry_ms(auth.user["idToken"])
    if expiry:
        print(f"ID token expires: {time.strftime('%Y-%m-%d %H:%M:%SZ', time.gmtime(expiry / 1000))}")
    print("You can now start the sync daemon with: docker compose up -d")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())