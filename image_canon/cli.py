"""Command line interface for image-canon-docker."""

from __future__ import annotations

import argparse
import logging
import os
import signal
import sys
import threading
import time
from pathlib import Path
from typing import Optional

from .api import ApiError, ImageCanonClient
from .auth import AuthError, load_auth, needs_refresh, refresh_session
from .downloader import (
    DEFAULT_SUBFOLDERS,
    ORIGINAL_SOURCES,
    SUBFOLDER_RULES,
    Downloader,
    SyncSummary,
)

log = logging.getLogger("image_canon")


def _default_auth_file() -> Path:
    env = os.environ.get("AUTH_FILE") or os.environ.get("IMAGE_CANON_AUTH_FILE")
    if env:
        return Path(env).expanduser()
    local = Path.cwd() / "config" / "auth.json"
    if local.exists():
        return local
    return Path.home() / ".config" / "image-canon-docker" / "auth.json"


def _default_download_dir() -> Path:
    env = os.environ.get("DOWNLOAD_DIR") or os.environ.get("IMAGE_CANON_DOWNLOAD_DIR")
    if env:
        return Path(env).expanduser()
    return Path.cwd() / "downloads"


def _subfolder_rule(value: str) -> str:
    # A type function, because argparse does not check defaults against choices
    # and the default here comes from the environment.
    if value not in SUBFOLDER_RULES:
        raise argparse.ArgumentTypeError(
            f"unknown rule {value!r}; choose from {', '.join(SUBFOLDER_RULES)}"
        )
    return value


def _print_summary(summary: SyncSummary) -> None:
    log.info(
        "listed=%d downloaded=%d skipped=%d failed=%d previews=%d pending_originals=%d",
        summary.listed,
        summary.downloaded,
        summary.skipped,
        summary.failed,
        summary.previews,
        summary.pending_originals,
    )


def _refresh_if_needed(auth, api) -> None:
    if needs_refresh(auth):
        log.info("ID token expired or near expiry; refreshing before syncing")
        refresh_session(auth, api)


def _run_once(args: argparse.Namespace) -> int:
    auth = load_auth(args.auth_file)
    api = ImageCanonClient(
        auth,
        api_base=args.api_base or os.environ.get("IMAGE_CANON_API_BASE"),
        debug=args.verbose or os.environ.get("IMAGE_CANON_DEBUG") == "1",
    )
    _refresh_if_needed(auth, api)
    downloader = Downloader(
        auth,
        api,
        args.download_dir,
        concurrency=args.concurrency,
        dry_run=args.dry_run,
        previews=args.previews,
        subfolders=args.subfolders,
    )
    summary = downloader.sync_once(args.max_items)
    _print_summary(summary)
    return 0 if summary.failed == 0 else 2


def _run_daemon(args: argparse.Namespace) -> int:
    auth = load_auth(args.auth_file)
    api = ImageCanonClient(
        auth,
        api_base=args.api_base or os.environ.get("IMAGE_CANON_API_BASE"),
        debug=args.verbose or os.environ.get("IMAGE_CANON_DEBUG") == "1",
    )
    downloader = Downloader(
        auth,
        api,
        args.download_dir,
        concurrency=args.concurrency,
        dry_run=args.dry_run,
        previews=args.previews,
        subfolders=args.subfolders,
    )

    stop = threading.Event()

    def _handle_stop(_signum, _frame) -> None:
        stop.set()

    signal.signal(signal.SIGTERM, _handle_stop)
    signal.signal(signal.SIGINT, _handle_stop)

    log.info(
        "Starting sync every %ss into %s (auth: %s)",
        args.interval,
        args.download_dir,
        args.auth_file,
    )

    failures = 0
    while not stop.is_set():
        try:
            _refresh_if_needed(auth, api)
            summary = downloader.sync_once(args.max_items)
            _print_summary(summary)
            failures = 0
        except AuthError as exc:
            log.error("Authentication failed: %s", exc)
            log.error("Run the login command again, then restart the container.")
            return 1
        except Exception as exc:  # noqa: BLE001 - keep the daemon alive
            failures += 1
            log.exception("Sync failed (%d/%d): %s", failures, 5, exc)
            if failures >= 5:
                log.error("Too many consecutive failures; exiting")
                return 1

        if stop.wait(args.interval):
            break

    log.info("Stopped")
    return 0


def _run_status(args: argparse.Namespace) -> int:
    from .auth import id_token_expiry_ms, jwt_payload

    try:
        auth = load_auth(args.auth_file)
    except AuthError as exc:
        print(f"Auth error: {exc}")
        return 1

    print(f"Auth file: {args.auth_file}")
    try:
        payload = jwt_payload(auth.user["idToken"])
        sub = payload.get("sub", "unknown")
        expiry = id_token_expiry_ms(auth.user["idToken"])
        if expiry:
            print(f"Account: {sub}")
            print(
                "ID token expires: "
                + time.strftime("%Y-%m-%d %H:%M:%SZ", time.gmtime(expiry / 1000))
            )
        else:
            print(f"Account: {sub}")
            print("ID token expiry: unknown")
    except AuthError:
        print("ID token: unreadable")

    manifest_path = Path(args.download_dir) / "manifest.json"
    if manifest_path.exists():
        try:
            import json

            data = json.loads(manifest_path.read_text(encoding="utf-8"))
            previews = data.get("previews") or {}
            # A legacy preview stays in "files" until its original arrives; skip
            # it there if "previews" has a newer entry for the same item.
            entries = list(previews.values()) + [
                entry
                for content_id, entry in (data.get("files") or {}).items()
                if content_id not in previews or entry.get("source") in ORIGINAL_SOURCES
            ]
            total = sum(int(entry.get("size") or 0) for entry in entries)
            print(f"Downloaded files: {len(entries)}")
            print(f"Download size: {_human_bytes(total)}")
            print(f"Last sync: {data.get('last_sync') or 'never'}")
        except Exception as exc:  # noqa: BLE001
            print(f"Manifest: could not read ({exc})")
    else:
        print("Downloaded files: 0 (no manifest yet)")

    print(f"Download directory: {args.download_dir}")
    return 0


def _human_bytes(value: int) -> str:
    units = ["B", "KiB", "MiB", "GiB", "TiB"]
    size = float(value)
    for unit in units:
        if size < 1024 or unit == units[-1]:
            return f"{size:.1f} {unit}" if unit != "B" else f"{int(size)} B"
        size /= 1024
    return f"{value} B"


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="image-canon-sync",
        description="Automatically download image.canon media to local disk",
    )
    parser.add_argument(
        "--auth-file",
        type=Path,
        default=None,
        help="Auth JSON path (default: $AUTH_FILE, ./config/auth.json, or ~/.config/image-canon-docker/auth.json)",
    )
    parser.add_argument(
        "--download-dir",
        type=Path,
        default=None,
        help="Directory for downloaded files (default: $DOWNLOAD_DIR or ./downloads)",
    )
    parser.add_argument("--api-base", default=None, help="Override API base URL (testing)")
    parser.add_argument("--verbose", action="store_true", help="Verbose logging")

    sub = parser.add_subparsers(dest="command", required=True)

    sync = sub.add_parser("sync", help="Download new items once or continuously")
    sync.add_argument("--auth-file", type=Path, default=None)
    sync.add_argument("--download-dir", type=Path, default=None)
    sync.add_argument("--api-base", default=None)
    sync.add_argument("--verbose", action="store_true")
    sync.add_argument("--once", action="store_true", help="Run one pass and exit")
    sync.add_argument(
        "--interval",
        type=int,
        default=int(os.environ.get("SYNC_INTERVAL_SECONDS", "3600")),
        help="Seconds between passes in daemon mode (default: 3600)",
    )
    sync.add_argument(
        "--max-items",
        type=int,
        default=None,
        help="Stop after processing this many items in one pass",
    )
    sync.add_argument(
        "--concurrency",
        type=int,
        default=int(os.environ.get("IMAGE_CANON_CONCURRENCY", "4")),
        help="Parallel downloads (default: 4)",
    )
    sync.add_argument("--dry-run", action="store_true", help="List what would be downloaded")

    sync.add_argument("--previews", action="store_true", help="Back up previews when originals are unavailable")

    sync.add_argument(
        "--subfolders",
        type=_subfolder_rule,
        default=os.environ.get("IMAGE_CANON_SUBFOLDERS") or DEFAULT_SUBFOLDERS,
        metavar="RULE",
        help=f"Date subfolders for new files: {', '.join(SUBFOLDER_RULES)} "
        f"(default: $IMAGE_CANON_SUBFOLDERS or {DEFAULT_SUBFOLDERS})",
    )

    status = sub.add_parser("status", help="Show auth and download summary")
    status.add_argument("--auth-file", type=Path, default=None)
    status.add_argument("--download-dir", type=Path, default=None)
    status.add_argument("--api-base", default=None)
    status.add_argument("--verbose", action="store_true")

    login = sub.add_parser("login", help="Open a browser and save an auth file")
    login.add_argument("--auth-file", type=Path, default=None)
    login.add_argument("--download-dir", type=Path, default=None)
    login.add_argument("--api-base", default=None)
    login.add_argument("--verbose", action="store_true")
    login.add_argument("--headless", action="store_true")
    login.add_argument("--timeout", type=int, default=300)

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    # Resolve defaults before command-specific handling.
    if args.auth_file is None:
        args.auth_file = _default_auth_file()
    if args.download_dir is None:
        args.download_dir = _default_download_dir()

    debug = args.verbose or os.environ.get("IMAGE_CANON_DEBUG") == "1"
    logging.basicConfig(
        level=logging.DEBUG if debug else logging.INFO,
        format="%(asctime)s %(levelname)s %(message)s",
    )
    if debug:
        # urllib3/botocore print full presigned URLs (including the temporary
        # session token) at DEBUG; keep those quiet and rely on our redacted logs.
        for name in (
            "botocore",
            "botocore.https",
            "urllib3",
            "urllib3.connectionpool",
        ):
            logger = logging.getLogger(name)
            logger.setLevel(logging.CRITICAL)
            logger.disabled = True

    if not Path(args.auth_file).exists() and (
        os.environ.get("AUTH_JSON")
        or os.environ.get("AUTH_JSON_B64")
        or os.environ.get("IMAGE_CANON_AUTH_JSON")
        or os.environ.get("IMAGE_CANON_AUTH_JSON_B64")
    ):
        log.warning(
            "AUTH_JSON/AUTH_JSON_B64 is set; prefer a mounted auth file or "
            "Docker secret. Environment variables can be visible in "
            "`docker inspect` and process listings."
        )

    if args.command == "login":
        from .login import main as login_main

        login_args = [
            "--auth-file",
            str(args.auth_file),
            "--api-base",
            args.api_base or "https://prd-fe-api.ihub.image.canon",
        ]
        if args.headless:
            login_args.append("--headless")
        login_args.extend(["--timeout", str(args.timeout)])
        return login_main(login_args)

    if args.command == "status":
        return _run_status(args)

    if args.command == "sync":
        try:
            if args.once or not args.interval:
                return _run_once(args)
            return _run_daemon(args)
        except AuthError as exc:
            log.error("Authentication error: %s", exc)
            return 1
        except ApiError as exc:
            log.error("Request failed: %s", exc)
            return 1

    parser.error(f"Unknown command: {args.command}")
    return 2


if __name__ == "__main__":
    raise SystemExit(main())